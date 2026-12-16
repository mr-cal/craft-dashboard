"""Tests for the GitHub GraphQL query/pagination layer."""

import logging
import re
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest
from craft_dashboard.collectors.github_graphql import (
    _HOTFIX_BRANCHES_QUERY,
    _ISSUES_QUERY,
    _PULL_REQUESTS_QUERY,
    _RELEASES_QUERY,
    _TAGS_QUERY,
    _graphql_query,
    _summarize_graphql_errors,
    classify_pr_ci_checks,
    classify_pr_review_status,
    fetch_issue_states,
    paginated_issues,
    paginated_pull_requests,
    paginated_releases_and_branches,
)
from github import GithubException


def _extract_pagination_arguments(query: str) -> list[tuple[str, str, int]]:
    return [
        (field_name, direction, int(value))
        for field_name, direction, value in re.findall(
            r"(\w+)\([^)]*\b(first|last):\s*(\d+)", query
        )
    ]


def _extract_pagination_limits(query: str) -> dict[str, int]:
    return {
        field_name: value
        for field_name, _, value in _extract_pagination_arguments(query)
    }


def _issue_node(number: int, updated_at: str = "2025-01-10T12:00:00Z") -> dict:
    return {
        "number": number,
        "title": f"Issue {number}",
        "body": "body text",
        "state": "OPEN",
        "createdAt": "2025-01-01T00:00:00Z",
        "updatedAt": updated_at,
        "closedAt": None,
        "url": f"https://github.com/canonical/repo/issues/{number}",
        "author": {"login": "octocat"},
        "labels": {"nodes": [{"name": "bug"}]},
        "comments": {"nodes": []},
        "timelineItems": {"nodes": []},
    }


class TestPaginatedIssues:
    def test_logs_full_rate_limit_block(self, caplog) -> None:
        requester = MagicMock()
        requester.graphql_query.return_value = (
            {},
            {
                "data": {
                    "rateLimit": {
                        "cost": 1,
                        "remaining": 4999,
                        "resetAt": "2025-01-10T13:00:00Z",
                    },
                    "repository": {
                        "issues": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [_issue_node(1)],
                        }
                    },
                }
            },
        )

        with caplog.at_level(
            logging.DEBUG, logger="craft_dashboard.collectors.github_graphql"
        ):
            results = list(
                paginated_issues(requester, owner="canonical", name="repo", since=None)
            )

        assert [node["number"] for node in results] == [1]
        assert "reset_at=2025-01-10 13:00:00+00:00" in caplog.records[0].message

    def test_single_page_yields_all_nodes(self) -> None:
        requester = MagicMock()
        requester.graphql_query.return_value = (
            {},
            {
                "data": {
                    "rateLimit": {
                        "cost": 1,
                        "remaining": 4999,
                        "resetAt": "2025-01-10T13:00:00Z",
                    },
                    "repository": {
                        "issues": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [_issue_node(1), _issue_node(2)],
                        }
                    },
                }
            },
        )

        results = list(
            paginated_issues(requester, owner="canonical", name="repo", since=None)
        )

        assert [node["number"] for node in results] == [1, 2]
        requester.graphql_query.assert_called_once()

    def test_follows_pagination_cursor_across_pages(self) -> None:
        requester = MagicMock()
        requester.graphql_query.side_effect = [
            (
                {},
                {
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 4999, "resetAt": None},
                        "repository": {
                            "issues": {
                                "pageInfo": {
                                    "hasNextPage": True,
                                    "endCursor": "CURSOR1",
                                },
                                "nodes": [_issue_node(1)],
                            }
                        },
                    }
                },
            ),
            (
                {},
                {
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 4998, "resetAt": None},
                        "repository": {
                            "issues": {
                                "pageInfo": {
                                    "hasNextPage": False,
                                    "endCursor": None,
                                },
                                "nodes": [_issue_node(2)],
                            }
                        },
                    }
                },
            ),
        ]

        results = list(
            paginated_issues(requester, owner="canonical", name="repo", since=None)
        )

        assert [node["number"] for node in results] == [1, 2]
        assert requester.graphql_query.call_count == 2
        second_call_variables = requester.graphql_query.call_args_list[1].args[1]
        assert second_call_variables["after"] == "CURSOR1"

    def test_passes_custom_states_to_query_variables(self) -> None:
        requester = MagicMock()
        requester.graphql_query.return_value = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 4999, "resetAt": None},
                    "repository": {
                        "issues": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [_issue_node(1)],
                        }
                    },
                }
            },
        )

        results = list(
            paginated_issues(
                requester,
                owner="canonical",
                name="repo",
                since=None,
                states=["OPEN", "CLOSED"],
            )
        )

        assert [node["number"] for node in results] == [1]
        call_variables = requester.graphql_query.call_args[0][1]
        assert call_variables["states"] == ["OPEN", "CLOSED"]


def _pr_node(number: int, updated_at: str = "2025-01-10T12:00:00Z") -> dict:
    return {
        "number": number,
        "title": f"PR {number}",
        "body": "body text",
        "state": "OPEN",
        "createdAt": "2025-01-01T00:00:00Z",
        "updatedAt": updated_at,
        "closedAt": None,
        "mergedAt": None,
        "url": f"https://github.com/canonical/repo/pull/{number}",
        "author": {"login": "octocat"},
        "labels": {"nodes": []},
        "additions": 10,
        "deletions": 2,
        "changedFiles": 3,
        "comments": {"nodes": []},
        "reviews": {"nodes": [{"author": {"login": "reviewer1"}, "state": "APPROVED"}]},
        "reviewThreads": {"nodes": []},
        "commits": {
            "nodes": [
                {
                    "commit": {
                        "checkSuites": {
                            "nodes": [
                                {
                                    "checkRuns": {
                                        "nodes": [
                                            {
                                                "name": "ci",
                                                "conclusion": "SUCCESS",
                                                "status": "COMPLETED",
                                            }
                                        ]
                                    }
                                }
                            ]
                        }
                    }
                }
            ]
        },
    }


def _release_node(tag: str, created_at: str) -> dict:
    return {
        "tagName": tag,
        "isPrerelease": False,
        "isDraft": False,
        "createdAt": created_at,
        "publishedAt": created_at,
    }


class TestPaginatedPullRequests:
    def test_filters_client_side_by_since(self) -> None:
        requester = MagicMock()
        requester.graphql_query.return_value = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 7, "remaining": 4990, "resetAt": None},
                    "repository": {
                        "pullRequests": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                _pr_node(2, updated_at="2025-01-10T12:00:00Z"),
                                _pr_node(1, updated_at="2025-01-05T00:00:00Z"),
                            ],
                        }
                    },
                }
            },
        )

        results = list(
            paginated_pull_requests(
                requester,
                owner="canonical",
                name="repo",
                since=datetime(2025, 1, 9, tzinfo=UTC),
            )
        )

        assert [node["number"] for node in results] == [2]

    def test_stops_paginating_after_first_pr_older_than_since(self) -> None:
        requester = MagicMock()
        requester.graphql_query.side_effect = [
            (
                {},
                {
                    "data": {
                        "rateLimit": {"cost": 7, "remaining": 4990, "resetAt": None},
                        "repository": {
                            "pullRequests": {
                                "pageInfo": {"hasNextPage": True, "endCursor": "CUR1"},
                                "nodes": [
                                    _pr_node(2, updated_at="2025-01-10T12:00:00Z"),
                                    _pr_node(1, updated_at="2025-01-05T00:00:00Z"),
                                ],
                            }
                        },
                    }
                },
            ),
            (
                {},
                {
                    "data": {
                        "rateLimit": {"cost": 7, "remaining": 4983, "resetAt": None},
                        "repository": {
                            "pullRequests": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [
                                    _pr_node(0, updated_at="2025-01-01T00:00:00Z")
                                ],
                            }
                        },
                    }
                },
            ),
        ]

        results = list(
            paginated_pull_requests(
                requester,
                owner="canonical",
                name="repo",
                since=datetime(2025, 1, 9, tzinfo=UTC),
            )
        )

        assert [node["number"] for node in results] == [2]
        requester.graphql_query.assert_called_once()

    def test_passes_custom_states_to_query_variables(self) -> None:
        requester = MagicMock()
        requester.graphql_query.return_value = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 7, "remaining": 4990, "resetAt": None},
                    "repository": {
                        "pullRequests": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [_pr_node(1)],
                        }
                    },
                }
            },
        )

        results = list(
            paginated_pull_requests(
                requester,
                owner="canonical",
                name="repo",
                since=None,
                states=["OPEN", "CLOSED", "MERGED"],
            )
        )

        assert [node["number"] for node in results] == [1]
        call_variables = requester.graphql_query.call_args[0][1]
        assert call_variables["states"] == ["OPEN", "CLOSED", "MERGED"]


class TestPaginatedReleasesAndBranches:
    def test_paginates_hotfix_branches_beyond_the_first_page(self) -> None:
        """B6: `refs(first: 100)` had no cursor, silently capping at 100.

        Repositories with more than 100 hotfix branches lost the remainder with
        no error, producing incomplete release dashboards.
        """
        requester = MagicMock()
        no_releases = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 4995, "resetAt": None},
                    "repository": {
                        "releases": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [],
                        }
                    },
                }
            },
        )
        branches_page_1 = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 4995, "resetAt": None},
                    "repository": {
                        "refs": {
                            "pageInfo": {"hasNextPage": True, "endCursor": "CUR1"},
                            "nodes": [{"name": f"hotfix/{i}"} for i in range(100)],
                        }
                    },
                }
            },
        )
        branches_page_2 = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 4995, "resetAt": None},
                    "repository": {
                        "refs": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [{"name": "hotfix/100"}, {"name": "hotfix/101"}],
                        }
                    },
                }
            },
        )
        no_tags = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 4995, "resetAt": None},
                    "repository": {
                        "tags": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [],
                        }
                    },
                }
            },
        )
        requester.graphql_query.side_effect = [
            no_releases,
            branches_page_1,
            branches_page_2,
            no_tags,
        ]

        _, branch_names = paginated_releases_and_branches(
            requester, owner="canonical", name="repo", known_since=None
        )

        assert len(branch_names) == 102
        assert branch_names[-1] == "hotfix/101"

    def test_paginates_tags_beyond_the_first_page(self) -> None:
        """B6: the aliased `tags: refs(first: 100)` connection had no cursor."""
        requester = MagicMock()

        def _page(cursor: str | None, tags: list[str]) -> tuple[dict, dict]:
            return (
                {},
                {
                    "data": {
                        "rateLimit": {"cost": 1, "remaining": 4995, "resetAt": None},
                        "repository": {
                            "tags": {
                                "pageInfo": {
                                    "hasNextPage": cursor is not None,
                                    "endCursor": cursor,
                                },
                                "nodes": [
                                    {
                                        "name": tag,
                                        "target": {
                                            "committedDate": "2025-01-01T00:00:00Z"
                                        },
                                    }
                                    for tag in tags
                                ],
                            }
                        },
                    }
                },
            )

        empty = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 4995, "resetAt": None},
                    "repository": {
                        "releases": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [],
                        },
                        "refs": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [],
                        },
                    },
                }
            },
        )
        requester.graphql_query.side_effect = [
            empty,
            empty,
            _page("CUR1", ["1.0.0"]),
            _page(None, ["2.0.0"]),
        ]

        releases, _ = paginated_releases_and_branches(
            requester, owner="canonical", name="repo", known_since=None
        )

        # Both pages' semver tags become synthetic releases.
        assert {r["tagName"] for r in releases} == {"1.0.0", "2.0.0"}

    def test_returns_releases_and_hotfix_branch_names(self) -> None:
        requester = MagicMock()
        requester.graphql_query.return_value = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 2, "remaining": 4995, "resetAt": None},
                    "repository": {
                        "releases": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                _release_node("v2.0.0", "2025-01-10T00:00:00Z"),
                                _release_node("v1.0.0", "2025-01-01T00:00:00Z"),
                            ],
                        },
                        "refs": {
                            "nodes": [{"name": "hotfix/1.0"}, {"name": "hotfix/2.0"}]
                        },
                    },
                }
            },
        )

        releases, branch_names = paginated_releases_and_branches(
            requester, owner="canonical", name="repo", known_since=None
        )

        assert [r["tagName"] for r in releases] == ["v2.0.0", "v1.0.0"]
        assert branch_names == ["hotfix/1.0", "hotfix/2.0"]

    def test_stops_paginating_once_known_release_reached(self) -> None:
        requester = MagicMock()
        empty_refs = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 4995, "resetAt": None},
                    "repository": {
                        "refs": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [],
                        },
                        "tags": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [],
                        },
                    },
                }
            },
        )
        requester.graphql_query.side_effect = [
            (
                {},
                {
                    "data": {
                        "rateLimit": {"cost": 2, "remaining": 4995, "resetAt": None},
                        "repository": {
                            "releases": {
                                "pageInfo": {
                                    "hasNextPage": True,
                                    "endCursor": "CUR1",
                                },
                                "nodes": [
                                    _release_node("v3.0.0", "2025-01-15T00:00:00Z"),
                                    _release_node("v2.0.0", "2025-01-10T00:00:00Z"),
                                ],
                            },
                        },
                    }
                },
            ),
            empty_refs,
            empty_refs,
        ]

        releases, _ = paginated_releases_and_branches(
            requester,
            owner="canonical",
            name="repo",
            known_since=datetime(2025, 1, 12, tzinfo=UTC),
        )

        assert [r["tagName"] for r in releases] == ["v3.0.0"]
        # One releases page (stopped at the watermark), plus one page each for
        # the hotfix-branch and tag queries.
        assert requester.graphql_query.call_count == 3

    def test_falls_back_to_semver_git_tags_when_no_release_entity(self) -> None:
        requester = MagicMock()
        requester.graphql_query.return_value = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 2, "remaining": 4995, "resetAt": None},
                    "repository": {
                        "releases": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                _release_node("7.5.8", "2024-10-25T00:00:00Z"),
                            ],
                        },
                        "refs": {"nodes": [{"name": "hotfix/7.5"}]},
                        "tags": {
                            "nodes": [
                                {
                                    "name": "7.5.9",
                                    "target": {"committedDate": "2025-09-05T20:51:48Z"},
                                },
                                {
                                    "name": "v1.2.3",
                                    "target": {
                                        "tagger": {"date": "2025-08-01T10:00:00Z"}
                                    },
                                },
                                {
                                    "name": "v1",  # non-semver should be skipped
                                    "target": {"committedDate": "2025-07-01T00:00:00Z"},
                                },
                                {
                                    "name": "7.5.9-rc1",  # prerelease suffix skipped
                                    "target": {"committedDate": "2025-09-01T00:00:00Z"},
                                },
                            ]
                        },
                    },
                }
            },
        )

        releases, branch_names = paginated_releases_and_branches(
            requester, owner="canonical", name="repo", known_since=None
        )

        assert [r["tagName"] for r in releases] == ["7.5.8", "7.5.9", "v1.2.3"]
        assert branch_names == ["hotfix/7.5"]


class TestClassifyPrReviewStatus:
    def test_changes_requested_wins_over_approval(self) -> None:
        reviews = [
            {"author": {"login": "alice"}, "state": "APPROVED"},
            {"author": {"login": "bob"}, "state": "CHANGES_REQUESTED"},
        ]

        status, count = classify_pr_review_status(reviews)

        assert status == "changes_requested"
        assert count == 2

    def test_all_approved(self) -> None:
        reviews = [{"author": {"login": "alice"}, "state": "APPROVED"}]

        status, count = classify_pr_review_status(reviews)

        assert status == "approved"
        assert count == 1

    def test_no_reviews_is_pending(self) -> None:
        status, count = classify_pr_review_status([])

        assert status == "pending"
        assert count == 0


class TestClassifyPrCiChecks:
    def test_classifies_passing_failing_pending(self) -> None:
        commits = [
            {
                "commit": {
                    "checkSuites": {
                        "nodes": [
                            {
                                "checkRuns": {
                                    "nodes": [
                                        {
                                            "name": "unit",
                                            "conclusion": "SUCCESS",
                                            "status": "COMPLETED",
                                        },
                                        {
                                            "name": "lint",
                                            "conclusion": "FAILURE",
                                            "status": "COMPLETED",
                                        },
                                        {
                                            "name": "deploy",
                                            "conclusion": None,
                                            "status": "IN_PROGRESS",
                                        },
                                    ]
                                }
                            }
                        ]
                    }
                }
            }
        ]

        passing, failing, pending = classify_pr_ci_checks(commits)

        assert passing == ["unit"]
        assert failing == ["lint"]
        assert pending == ["deploy"]

    def test_no_commits_returns_empty_lists(self) -> None:
        assert classify_pr_ci_checks([]) == ([], [], [])

    def test_null_check_suites_returns_empty_lists(self) -> None:
        """A node hit by RESOURCE_LIMITS_EXCEEDED may have checkSuites: None."""
        commits = [{"commit": {"checkSuites": None}}]

        assert classify_pr_ci_checks(commits) == ([], [], [])

    def test_null_check_suites_nodes_returns_empty_lists(self) -> None:
        """checkSuites can be a dict with a null "nodes" list too."""
        commits = [{"commit": {"checkSuites": {"nodes": None}}}]

        assert classify_pr_ci_checks(commits) == ([], [], [])

    def test_null_check_runs_returns_empty_lists(self) -> None:
        commits = [{"commit": {"checkSuites": {"nodes": [{"checkRuns": None}]}}}]

        assert classify_pr_ci_checks(commits) == ([], [], [])

    def test_null_check_runs_nodes_returns_empty_lists(self) -> None:
        commits = [
            {"commit": {"checkSuites": {"nodes": [{"checkRuns": {"nodes": None}}]}}}
        ]

        assert classify_pr_ci_checks(commits) == ([], [], [])


class TestFetchIssueStates:
    def test_fetches_and_parses_states_for_numbers(self) -> None:
        requester = MagicMock()
        requester.graphql_query.return_value = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 4999, "resetAt": None},
                    "repository": {
                        "i101": {
                            "state": "CLOSED",
                            "closedAt": "2025-01-05T10:00:00Z",
                        },
                        "i102": {
                            "state": "MERGED",
                            "closedAt": "2025-01-06T11:00:00Z",
                            "mergedAt": "2025-01-06T11:00:00Z",
                        },
                        "i103": {
                            "state": "OPEN",
                            "closedAt": None,
                        },
                    },
                }
            },
        )

        results = fetch_issue_states(requester, "canonical", "repo", [101, 102, 103])

        assert results[101] == {
            "state": "closed",
            "closed_at": datetime(2025, 1, 5, 10, 0, tzinfo=UTC),
            "merged_at": None,
        }
        # MERGED stays distinct from CLOSED even when mergedAt is present.
        assert results[102] == {
            "state": "merged",
            "closed_at": datetime(2025, 1, 6, 11, 0, tzinfo=UTC),
            "merged_at": datetime(2025, 1, 6, 11, 0, tzinfo=UTC),
        }
        assert results[103] == {
            "state": "open",
            "closed_at": None,
            "merged_at": None,
        }

    def test_merged_with_nulled_merged_at_still_reports_merged(self) -> None:
        """A partial error nulling mergedAt must not flatten MERGED to closed.

        This is the Bug A regression at the fetch layer: reconcile keys off
        the raw state precisely because mergedAt can arrive null for a merged
        PR.
        """
        requester = MagicMock()
        requester.graphql_query.return_value = (
            {},
            {
                "data": {
                    "rateLimit": {"cost": 1, "remaining": 4999, "resetAt": None},
                    "repository": {
                        "i200": {
                            "state": "MERGED",
                            "closedAt": "2025-01-06T11:00:00Z",
                            "mergedAt": None,
                        },
                    },
                }
            },
        )

        results = fetch_issue_states(requester, "canonical", "repo", [200])

        assert results[200] == {
            "state": "merged",
            "closed_at": datetime(2025, 1, 6, 11, 0, tzinfo=UTC),
            "merged_at": None,
        }

    def test_empty_numbers_returns_empty_dict(self) -> None:
        requester = MagicMock()
        assert fetch_issue_states(requester, "canonical", "repo", []) == {}
        requester.graphql_query.assert_not_called()


class TestSummarizeGraphqlErrors:
    def test_dedupes_and_joins_messages(self) -> None:
        errors = [
            {"type": "RESOURCE_LIMITS_EXCEEDED", "message": "Resource limits."},
            {"type": "RESOURCE_LIMITS_EXCEEDED", "message": "Resource limits."},
            {"type": "OTHER", "message": "Something else."},
        ]

        summary = _summarize_graphql_errors(errors)

        assert summary == (
            "RESOURCE_LIMITS_EXCEEDED: Resource limits.; OTHER: Something else."
        )

    def test_truncates_long_summary(self) -> None:
        errors = [{"type": "E", "message": "x" * 1000}]

        summary = _summarize_graphql_errors(errors)

        assert len(summary) <= 520
        assert summary.endswith("... (truncated)")

    def test_empty_errors_returns_unknown(self) -> None:
        assert _summarize_graphql_errors([]) == "unknown error"


class TestGraphqlQueryPartialRecovery:
    def test_recovers_partial_data_when_repository_present(self, caplog) -> None:
        requester = MagicMock()
        partial_body = {
            "data": {"repository": {"issues": {"nodes": []}}},
            "errors": [
                {"type": "RESOURCE_LIMITS_EXCEEDED", "message": "Resource limits."}
            ],
        }
        requester.graphql_query.side_effect = GithubException(
            400, data=partial_body, headers={}
        )

        with caplog.at_level(logging.WARNING):
            result = _graphql_query(
                requester, _ISSUES_QUERY, {}, owner="canonical", name="rockcraft"
            )

        assert result == partial_body["data"]
        assert "RESOURCE_LIMITS_EXCEEDED" in caplog.text
        # The raw megabyte-scale error body must not leak into the logs.
        assert "Resource limits." in caplog.text

    def test_raises_concise_error_when_data_unusable(self) -> None:
        requester = MagicMock()
        body = {
            "data": None,
            "errors": [{"type": "SOME_ERROR", "message": "Totally broken."}],
        }
        requester.graphql_query.side_effect = GithubException(
            400, data=body, headers={}
        )

        with pytest.raises(GithubException) as exc_info:
            _graphql_query(
                requester, _ISSUES_QUERY, {}, owner="canonical", name="rockcraft"
            )

        assert exc_info.value.data is None
        assert "SOME_ERROR: Totally broken." in str(exc_info.value)
        # No raw JSON dump of the (potentially huge) response body.
        assert "Totally broken." in str(exc_info.value)
        assert str(exc_info.value).count("Totally broken.") == 1

    def test_returns_data_directly_on_success(self) -> None:
        requester = MagicMock()
        requester.graphql_query.return_value = (
            {},
            {"data": {"repository": {"issues": {"nodes": []}}}},
        )

        result = _graphql_query(
            requester, _ISSUES_QUERY, {}, owner="canonical", name="rockcraft"
        )

        assert result == {"repository": {"issues": {"nodes": []}}}


class TestNodeLimits:
    def test_issues_query_stays_under_github_node_limit(self) -> None:
        sizes = _extract_pagination_limits(_ISSUES_QUERY)

        # issues(first: 50) with child connections:
        # - labels(first: 20) -> 20
        # - comments(last: 10) -> 10
        # - timelineItems(last: 20) -> 20
        # Per issue = 1 issue node + 20 + 10 + 20 = 51.
        # Per page = 50 * 51 = 2,550 nodes.
        max_nodes_per_page = sizes["issues"] * (
            1 + sizes["labels"] + sizes["comments"] + sizes["timelineItems"]
        )

        assert max_nodes_per_page == 2_550
        assert max_nodes_per_page < 500_000

    def test_pull_requests_query_stays_under_github_node_limit(self) -> None:
        sizes = _extract_pagination_limits(_PULL_REQUESTS_QUERY)

        # pullRequests(first: 50) with child connections:
        # - labels(first: 20) -> 20
        # - comments(last: 10) -> 10
        # - reviews(last: 20) -> 20
        # - reviewThreads(first: 50) -> 50
        # - commits(last: 1) -> checkSuites(first: 10) -> checkRuns(first: 20)
        #   contributes 1 commit node + (1 * 10) checkSuites nodes
        #   + (1 * 10 * 20) checkRuns nodes = 211 nodes.
        # Per PR = 1 PR node + 20 + 10 + 20 + 50 + 211 = 312.
        # Per page = 25 * 312 = 7,800 nodes.
        max_nodes_per_page = sizes["pullRequests"] * (
            1
            + sizes["labels"]
            + sizes["comments"]
            + sizes["reviews"]
            + sizes["reviewThreads"]
            + sizes["commits"]
            + sizes["commits"] * sizes["checkSuites"]
            + sizes["commits"] * sizes["checkSuites"] * sizes["checkRuns"]
        )

        assert max_nodes_per_page == 7_800
        assert max_nodes_per_page < 500_000

    def test_releases_and_branches_queries_stay_under_github_node_limit(self) -> None:
        # Releases, hotfix branches, and tags are now three separate queries so
        # each `refs` connection can follow its own cursor. Each is well under
        # GitHub's node limit on its own.
        assert _extract_pagination_limits(_RELEASES_QUERY)["releases"] == 20
        assert _extract_pagination_limits(_HOTFIX_BRANCHES_QUERY)["refs"] == 100
        assert _extract_pagination_limits(_TAGS_QUERY)["refs"] == 100

    def test_queries_lock_in_all_page_size_arguments(self) -> None:
        assert _extract_pagination_limits(_ISSUES_QUERY) == {
            "issues": 50,
            "labels": 20,
            "comments": 10,
            "timelineItems": 20,
        }

        assert _extract_pagination_arguments(_ISSUES_QUERY) == [
            ("issues", "first", 50),
            ("labels", "first", 20),
            ("comments", "last", 10),
            ("timelineItems", "last", 20),
        ]

        assert _extract_pagination_limits(_PULL_REQUESTS_QUERY) == {
            "pullRequests": 25,
            "labels": 20,
            "comments": 10,
            "reviews": 20,
            "reviewThreads": 50,
            "commits": 1,
            "checkSuites": 10,
            "checkRuns": 20,
        }

        assert _extract_pagination_arguments(_PULL_REQUESTS_QUERY) == [
            ("pullRequests", "first", 25),
            ("labels", "first", 20),
            ("comments", "last", 10),
            ("reviews", "last", 20),
            ("reviewThreads", "first", 50),
            ("commits", "last", 1),
            ("checkSuites", "first", 10),
            ("checkRuns", "first", 20),
        ]

        assert _extract_pagination_limits(_RELEASES_QUERY) == {"releases": 20}
        assert _extract_pagination_arguments(_RELEASES_QUERY) == [
            ("releases", "first", 20),
        ]

        assert _extract_pagination_limits(_HOTFIX_BRANCHES_QUERY) == {"refs": 100}
        assert _extract_pagination_arguments(_HOTFIX_BRANCHES_QUERY) == [
            ("refs", "first", 100),
        ]

        # The tags query aliases the connection (`tags: refs(...)`), so the
        # extractor still reports the underlying `refs` field name.
        assert _extract_pagination_limits(_TAGS_QUERY) == {"refs": 100}
        assert _extract_pagination_arguments(_TAGS_QUERY) == [
            ("refs", "first", 100),
        ]
