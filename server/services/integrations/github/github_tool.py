from server.services.integrations.github.github_formatter import (
    format_issues,
    format_pull_requests,
    format_repositories,
    format_repository_details,
)
from server.services.integrations.github.github_service import (
    create_issue,
    get_authenticated_user,
    get_recent_activity,
    get_repository,
    list_issues,
    list_pull_requests,
    list_repositories,
)


def github_get_user(user_id: int):
    """
    Returns basic information about the authenticated GitHub user.
    """

    user = get_authenticated_user(user_id)

    return {
        "username": user["login"],
        "name": user.get("name"),
        "profile_url": user["html_url"],
    }


def github_list_repositories(user_id: int):
    """
    Returns a simplified list of repositories.
    """

    repositories = list_repositories(user_id)

    results = []

    for repo in repositories:
        results.append(
            {
                "name": repo["name"],
                "private": repo["private"],
                "url": repo["html_url"],
            }
        )

    return format_repositories(results)


def github_repository_details(
    user_id: int,
    owner: str,
    repo: str,
):
    """
    Returns simplified repository details.
    """

    repository = get_repository(
        user_id=user_id,
        owner=owner,
        repo=repo,
    )

    return format_repository_details({
        "name": repository["name"],
        "description": repository["description"],
        "private": repository["private"],
        "default_branch": repository["default_branch"],
        "stars": repository["stargazers_count"],
        "forks": repository["forks_count"],
        "open_issues": repository["open_issues_count"],
        "url": repository["html_url"],
    })


def github_list_issues(
    user_id: int,
    owner: str,
    repo: str,
):
    """
    Returns simplified GitHub issues.
    """

    issues = list_issues(
        user_id=user_id,
        owner=owner,
        repo=repo,
    )

    results = []

    for issue in issues:

        # Skip pull requests
        if "pull_request" in issue:
            continue

        results.append(
            {
                "number": issue["number"],
                "title": issue["title"],
                "state": issue["state"],
                "url": issue["html_url"],
            }
        )

    return format_issues(results)


def github_create_issue(
    user_id: int,
    owner: str,
    repo: str,
    title: str,
    body: str = "",
):
    """
    Creates a GitHub issue.
    """

    issue = create_issue(
        user_id=user_id,
        owner=owner,
        repo=repo,
        title=title,
        body=body,
    )

    return {
        "number": issue["number"],
        "title": issue["title"],
        "state": issue["state"],
        "url": issue["html_url"],
    }


def github_list_pull_requests(
    user_id: int,
    owner: str,
    repo: str,
):
    """
    Returns simplified pull requests.
    """

    pull_requests = list_pull_requests(
        user_id=user_id,
        owner=owner,
        repo=repo,
    )

    results = []

    for pr in pull_requests:
        results.append(
            {
                "number": pr["number"],
                "title": pr["title"],
                "state": pr["state"],
                "url": pr["html_url"],
            }
        )

    return format_pull_requests(results)



def _push_commit_count(payload: dict) -> int:
    """How many commits a PushEvent carried.

    `size` first, `commits` only as a fallback. The Events API reports the
    push's commit count in `size`, and the `commits` array beside it is a
    convenience sample, not the record: GitHub caps it at 20 entries and
    returns it empty on plenty of real pushes. Counting the array therefore
    reported "Pushed 0 commit(s)" for pushes that plainly had commits in them,
    which is what was seen against AI-Video-Assistant.

    `distinct_size` is deliberately not preferred: it excludes commits already
    reachable from another ref, so a push of three commits can report one, and
    the user is asking what they pushed rather than what was new to the graph.

    A push event is one event however many commits it carried, which is why
    this counts the payload rather than the events -- the two are not the same
    number and the summary should not conflate them.
    """

    size = payload.get("size")

    # Not `if size:` -- a push really can report zero commits (a forced
    # update to an existing ref), and that zero is the correct answer rather
    # than a reason to go looking in the array.
    if isinstance(size, int) and size >= 0:
        return size

    commits = payload.get("commits")

    if isinstance(commits, list):
        return len(commits)

    return 0


def github_get_recent_activity(
    user_id: int,
    max_results=20,
):
    """
    Returns recent GitHub activity in a readable format.
    """

    events = get_recent_activity(
        user_id=user_id,
        max_results=max_results,
    )

    if not events:
        return "No recent GitHub activity found."

    results = []

    for event in events:
        event_type = event.get("type", "Unknown")
        repo = event.get("repo", {}).get("name", "Unknown repository")
        created_at = event.get("created_at", "")

        if event_type == "PushEvent":
            count = _push_commit_count(event.get("payload") or {})
            description = (
                f"Pushed {count} commit{'' if count == 1 else 's'}"
            )

        elif event_type == "IssuesEvent":
            action = event.get("payload", {}).get("action", "updated")
            issue = event.get("payload", {}).get("issue", {})
            description = f"{action.capitalize()} issue #{issue.get('number', '')}: {issue.get('title', '')}"

        elif event_type == "PullRequestEvent":
            action = event.get("payload", {}).get("action", "updated")
            pr = event.get("payload", {}).get("pull_request", {})
            description = f"{action.capitalize()} PR #{pr.get('number', '')}: {pr.get('title', '')}"

        elif event_type == "CreateEvent":
            ref_type = event.get("payload", {}).get("ref_type", "resource")
            description = f"Created {ref_type}"

        elif event_type == "DeleteEvent":
            ref_type = event.get("payload", {}).get("ref_type", "resource")
            description = f"Deleted {ref_type}"

        elif event_type == "WatchEvent":
            description = "Starred repository"

        else:
            description = event_type.replace("Event", "")

        results.append(
            f"- {description} in `{repo}` ({created_at})"
        )

    return "## 🐙 Recent GitHub Activity\n\n" + "\n".join(results)
