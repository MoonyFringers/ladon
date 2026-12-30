"""Crawl Hacker News comments using the external ladon-hackernews adapter."""

# --8<-- [start:example]
from operator import attrgetter

from ladon_hackernews import HNPlugin

from ladon import (
    ExpansionNotReadyError,
    HttpClient,
    HttpClientConfig,
    RunConfig,
    RunResult,
    run_crawl,
)


def print_comment(comment: object, story: object) -> None:
    # Full precision requires ladon-hackernews to narrow its object signatures.
    get_id = attrgetter("id")
    print(get_id(story), get_id(comment))


def run_example() -> list[RunResult]:
    plugin = HNPlugin(top=10)
    results: list[RunResult] = []
    with HttpClient(
        HttpClientConfig(user_agent="my-hn-research-bot/1.0")
    ) as client:
        for story_ref in plugin.source.discover(client):
            try:
                result = run_crawl(
                    story_ref,
                    plugin,
                    client,
                    RunConfig(leaf_limit=50),
                    on_leaf=print_comment,
                )
            except ExpansionNotReadyError:
                continue  # Rediscover this story on the next scheduled run.
            results.append(result)
            print(result.leaves_consumed, result.leaves_failed, result.failures)
    return results


if __name__ == "__main__":
    run_example()
# --8<-- [end:example]
