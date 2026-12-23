"""GitHub's answers about the release of one tag, for the fakes of the release tests."""

from steuermaschine_heinzel.native.release_lib.one_release import QUERY


def answer(rows, args):
    """What `gh api ARGS` prints for the releases ROWS, None for "not found": a draft has no address by its tag, GraphQL names it
    by its number, and only there (REST, by the number) stand its date and its files."""
    if args[0] == "graphql":
        tag = next(word.removeprefix("tag=") for word in args if word.startswith("tag="))
        row = next((r for r in rows if r["tag_name"] == tag), None)
        return {"data": {"repository": {"release": row and {"databaseId": row["id"]}}}}
    kind, _, name = args[0].partition("/releases/")[2].rpartition("/")
    return next((r for r in rows if (kind == "tags" and r["tag_name"] == name and not r["draft"]) or (not kind and str(r["id"]) == name)), None)


def asks_releases(path, words):
    """Whether a fake GitHub should give `answer` to a call with PATH and WORDS."""
    return "/releases/" in path or (path == "graphql" and any(QUERY in word for word in words))
