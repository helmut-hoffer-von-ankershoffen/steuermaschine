"""The command line: go contract, help contract and lint, --format, plugin merge rules, conformance kit."""

import json
from pathlib import Path

import pytest
import typer
from pydantic import BaseModel, ConfigDict, Field

from steuermaschine import ALARM, API_VERSION, PROG, helpdoc, models, verdicts
from steuermaschine.app import OUT, Runtime, command_tree
from steuermaschine.config import Project
from steuermaschine.engine import Pipeline, Step, Subject, Wait
from steuermaschine.helpdoc import H
from steuermaschine.hookspecs import hookimpl
from steuermaschine.plugins import Alarm, GoItem, Settings, stack_of
from steuermaschine.testing import check_plugin, fake_providers, invoke


def identify(providers, settings, arg):
    return Subject(key=arg, label=f"head {arg}", fingerprint={"head": arg}, facts={})


def waits(ctx):
    raise Wait("CI is running", "CI")


class DemoSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")
    colour: str = Field("blue", description="A colour.")


class Demo:
    name = "demo"

    @hookimpl
    def sm_api_version(self):
        return API_VERSION

    @hookimpl
    def sm_settings(self):
        return DemoSettings

    @hookimpl
    def sm_pipelines(self, settings):
        return [Pipeline("head", "ship", "Ship one head.", [Step("ci", waits)], identify)]

    @hookimpl
    def sm_commands(self, runtime):
        app = typer.Typer()
        extra = typer.Typer(help=H("extra: things of the demo plugin.", "Use when testing.", "nothing (read-only).", "sm extra hi", "sm go"))
        app.add_typer(extra, name="extra")

        @extra.command("hi", help=H("Say hi.", "Use when testing.", "nothing (read-only).", "sm extra hi", "sm go"))
        def hi() -> None:
            typer.echo("hi")

        head = typer.Typer(help=H("head: the plugin's own head group.", "Use when testing.", "nothing (read-only).", "sm head mine", "sm go"))
        app.add_typer(head, name="head")

        @head.command("ship", help=H("The plugin's own ship.", "Use when testing.", "nothing (read-only).", "sm head ship", "sm go"))
        def ship() -> None:
            typer.echo("plugin ship")

        @head.command("mine", help=H("Only the plugin has this.", "Use when testing.", "nothing (read-only).", "sm head mine", "sm go"))
        def mine() -> None:
            typer.echo("mine")

        selfish = typer.Typer(help="tries to replace a reserved word")
        app.add_typer(selfish, name="self")

        @selfish.command("config")
        def config() -> None:
            typer.echo("hijacked")

        return app

    @hookimpl
    def sm_go_items(self, providers, settings):
        return [GoItem(60, "plugin says: backlog of 2", "sm extra hi")]


class Native(Demo):
    @hookimpl
    def sm_native_paths(self, settings):
        return {"head ship"}


@pytest.fixture(autouse=True)
def text_format(monkeypatch):
    monkeypatch.delenv("SM_FORMAT", raising=False)
    OUT["format"] = "text"
    yield
    OUT["format"] = "text"


def rt(plugin=None, providers=None, **project):
    stack = stack_of(plugin or Demo())
    project.setdefault("allow_unreviewed", True)  # the core's writers (alarm ack, focus, review verdict) are under the review gate
    return Runtime(Project(name="proj", plugin=stack.name, root=Path("."), plugins=stack.names, **project), stack, Settings({"demo": {"colour": "blue"}}),
                   _providers=providers or fake_providers())


def test_go_idle_then_names_the_plugins_item_and_is_read_only():
    r = rt()
    writes = r.providers.store.writes
    out = invoke(r, ["go"])
    assert out.exit_code == 0 and "PHASE    plugin says: backlog of 2" in out.stdout and "NEXT     sm extra hi" in out.stdout
    assert r.providers.store.writes == writes and "(read-only)" in out.stdout


def test_go_gets_a_store_that_cannot_write():
    from steuermaschine.defaults import ReadOnlyStore

    with pytest.raises(PermissionError):
        ReadOnlyStore(fake_providers().store).save("x", "y", {})


def test_go_json_is_one_document_that_fits_the_model():
    r = rt(Native())
    invoke(r, ["head", "ship", "abc"])
    out = invoke(r, ["--format", "json", "go"])
    doc = models.GoReport.model_validate(json.loads(out.stdout))
    assert doc.read_only and doc.state.runs == {"waiting": 1} and doc.next == "sm extra hi"
    assert [i.phase for i in doc.also] == ["head abc: ci: CI is running"] and doc.also[0].waiting_on == "CI"


def test_a_stalled_wait_is_an_alert_first_in_go_and_exit_3_until_acknowledged():
    r = rt(Native())
    assert invoke(r, ["head", "ship", "abc"]).exit_code == 75
    r.providers.clock.t += 16 * 60
    out = invoke(r, ["go"])
    assert out.exit_code == ALARM and "PHASE    ALERT stall:head.ship:abc" in out.stdout and "has waited 16 min" in out.stdout
    assert invoke(r, ["alarm", "ack", "stall:head.ship:abc"]).exit_code == 0
    assert invoke(r, ["go"]).exit_code == 0 and "ACKED" in invoke(r, ["alarm", "list"]).stdout


def test_plugin_alarms_show_up():
    class Loud(Demo):
        @hookimpl
        def sm_alarms(self, providers, settings):
            return [Alarm("main-red", "alert", "main is red", "sm extra hi")]

    out = invoke(rt(Loud()), ["--format", "json", "alarm", "list"])
    assert out.exit_code == ALARM and json.loads(out.stdout)[0]["key"] == "main-red"


def test_focus_ranks_a_head_first():
    r = rt(Native())
    invoke(r, ["head", "ship", "abc"])
    invoke(r, ["focus", "add", "abc", "--for", "1.2.3"])
    out = invoke(r, ["--format", "json", "go"])
    assert json.loads(out.stdout)["state"]["focus"] == ["abc"]


def test_bare_command_tree_has_core_and_plugin_commands_and_the_plugin_owns_its_words():
    r = rt()
    root = command_tree(r)
    assert {"go", "head", "release", "review", "focus", "alarm", "tools", "self", "extra"} <= set(root.commands)
    assert invoke(r, ["head", "ship"]).stdout.strip() == "plugin ship"  # the plugin's head replaces the core's
    assert invoke(r, ["head", "mine"]).stdout.strip() == "mine"


def test_native_paths_keep_the_engine_command_and_merge_the_rest_of_the_group():
    r = rt(Native())
    assert invoke(r, ["head", "ship", "abc"]).exit_code == 75  # the engine's
    assert invoke(r, ["head", "mine"]).stdout.strip() == "mine"  # the plugin's, same group
    assert "abc" in invoke(r, ["head", "status"]).stdout  # the core's status stays next to it


def test_status_ignores_legacy_replan_archives_and_lists_current_runs():
    r = rt(Native())
    store = r.providers.store
    store.save("runs.release.cut.replanned", "1.2.3", {"schema": 1, "at": 0, "original": {}, "proof": {}})
    assert invoke(r, ["head", "ship", "abc"]).exit_code == 75

    text = invoke(r, ["head", "status"])
    assert text.exit_code == 0 and "abc" in text.stdout
    result = invoke(r, ["head", "status", "--json"])
    assert result.exit_code == 0
    assert [(row["pipeline"], row["key"]) for row in json.loads(result.stdout)] == [("head.ship", "abc")]
    release = invoke(r, ["release", "status", "--all", "--json"])
    assert release.exit_code == 0 and json.loads(release.stdout) == []


def test_self_is_reserved():
    assert "hijacked" not in invoke(rt(), ["self", "config"]).stdout


def test_help_contract_holds_for_the_whole_tree_and_lint_finds_a_violation():
    r = rt(Native())
    assert invoke(r, ["self", "lint"]).exit_code == 0

    class Sloppy(Demo):
        @hookimpl
        def sm_commands(self, runtime):
            app = typer.Typer()

            @app.command("oops", help="Does things.")
            def oops() -> None:
                pass

            @app.callback()
            def cb() -> None:
                pass

            return app

    out = invoke(rt(Sloppy()), ["self", "lint"])
    assert out.exit_code == 1 and "sm oops: missing WCEN" in out.stdout


def test_lint_is_strict_every_argument_and_option_has_help_and_hidden_commands_count():
    class Bare(Demo):
        @hookimpl
        def sm_commands(self, runtime):
            app = typer.Typer()

            @app.command("bare", hidden=True, help=H("Do it.", "Use when needed.", "nothing (read-only).", "sm bare X", "sm go"))
            def bare(thing: str = typer.Argument(..., metavar="THING"), loud: bool = typer.Option(False, "--loud"),
                     quiet: bool = typer.Option(False, "--quiet", help="Say less.")) -> None:
                pass

            @app.callback()
            def cb() -> None:
                pass

            return app

    out = invoke(rt(Bare()), ["self", "lint"])
    assert out.exit_code == 1 and "sm bare: missing A (no help: THING, --loud)" in out.stdout


@pytest.mark.parametrize(("text", "letters"), [
    (H("Do it.", "Use when needed.", "nothing (read-only).", "sm x", "sm y"), ""),
    ("Do it.", "WCEN"), ("", "PWCEN"), ("x" * 141 + "\nUse when y\nChanges: z\nExample: a\nNext: b", "P"),
])
def test_missing_letters(text, letters):
    assert helpdoc.missing(text) == letters


def test_help_runs_nothing_and_says_sm():
    r = rt()
    out = invoke(r, ["self", "--help"])
    assert out.exit_code == 0 and out.stdout.startswith(f"Usage: {PROG} self") and r.providers.store.writes == 0


def test_tree_is_data_for_skills_and_mcp_tools():
    rows = json.loads(invoke(rt(Native()), ["--format", "json", "self", "tree"]).stdout)
    by = {r["path"]: r for r in rows}
    assert by["sm go"]["read_only"] and not by["sm head ship"]["read_only"] and "--approved" in by["sm head ship"]["options"]


def test_json_format_errors_are_one_object_with_error_code_hint():
    out = invoke(rt(), ["--format", "json", "self", "schema", "Nope"])
    doc = json.loads(out.stdout)
    assert out.exit_code == 2 and doc["code"] == 2 and "no model" in doc["error"] and "GoReport" in doc["hint"]


def test_every_core_read_command_prints_exactly_one_json_document():
    r = rt(Native())
    invoke(r, ["head", "ship", "abc"])
    for args in (["go"], ["head", "status"], ["release", "status"], ["review", "next"], ["focus", "list"], ["alarm", "list"], ["self", "gates"], ["tools", "map"],
                 ["self", "config"], ["self", "tree"], ["self", "lint"], ["self", "schema"], ["self", "schema", "GoReport"], ["head", "ship", "abc"]):
        out = invoke(r, ["--format", "json", *args])
        json.loads(out.stdout)  # one document, nothing else on stdout
    assert json.loads(invoke(r, ["head", "status", "--json"]).stdout)[0]["key"] == "abc"  # the old spelling still works


def test_schema_is_published_for_every_model():
    for name in models.MODELS:
        assert json.loads(invoke(rt(), ["self", "schema", name]).stdout)["title"] == name


def test_self_config_says_where_each_value_came_from():
    r = rt()
    r.sources = {"demo.colour": "environment SM_DEMO__COLOUR"}
    out = invoke(r, ["self", "config"])
    assert "demo.colour = 'blue'   [environment SM_DEMO__COLOUR]" in out.stdout and "project.name = 'proj'" in out.stdout


def test_conformance_kit_accepts_a_good_plugin_and_names_what_is_wrong_with_a_bad_one():
    assert check_plugin(Native(), {"colour": "blue"}) == []

    class Loose(BaseModel):
        colour: str = "blue"

    class Bad(Demo):
        @hookimpl
        def sm_settings(self):
            return Loose

        @hookimpl
        def sm_pipelines(self, settings):
            return [Pipeline("head", "ship", "Ship.", [Step("a", waits, external=True), Step("a", waits, gates=("nope",))], identify)]

        @hookimpl
        def sm_traps(self, settings):
            return {"head.ship.zzz": "x"}

        @hookimpl
        def sm_forge(self):
            return object()

    text = "\n".join(check_plugin(Bad(), {}))
    for needle in ("extra='forbid'", "needs a description", "step names repeat", "external step needs `plan`",
                   "gate 'nope' is not defined", "trap 'head.ship.zzz' names no step", "provider forge (object) does not satisfy Forge"):
        assert needle in text, needle


def test_a_plugin_fails_loudly_at_load_for_an_unknown_hook_a_wrong_signature_or_another_api_version():
    from steuermaschine.plugins import PluginError

    class Typo(Demo):
        @hookimpl
        def sm_pipeline(self, settings):  # the hook is sm_pipelines
            return []

    class WrongArguments(Demo):
        @hookimpl
        def sm_gates(self, settings, colour):
            return []

    class Old(Demo):
        @hookimpl
        def sm_api_version(self):
            return 0

    class NoVersion:
        name = "noversion"

        @hookimpl
        def sm_gates(self, settings):
            return []

    for bad, needle in ((Typo(), "unknown hook"), (WrongArguments(), "colour"), (Old(), "plugin API 0"), (NoVersion(), "sm_api_version is missing")):
        with pytest.raises(PluginError, match=needle):
            stack_of(bad)


def test_self_plugins_and_self_hooks_describe_the_stack():
    out = invoke(rt(Native()), ["--format", "json", "self", "plugins"])
    row = json.loads(out.stdout)[0]
    assert (row["order"], row["name"], row["layer"]) == (1, "demo", "base") and "sm_pipelines" in row["hooks"] and "sm_native_paths" in row["hooks"]
    hooks = {r["hook"]: r for r in json.loads(invoke(rt(), ["--format", "json", "self", "hooks"]).stdout)}
    assert hooks["sm_forge"]["kind"].startswith("provider") and hooks["sm_step_run"]["kind"] == "wrapper" and hooks["sm_traps"]["arguments"] == ["settings"]


def one_document(out, model):
    """A json-mode write: exit 0 and stdout is exactly one JSON document that fits `model`."""
    assert out.exit_code == 0, out.stdout + out.stderr
    return model.model_validate(json.loads(out.stdout))


def test_alarm_ack_in_json_prints_one_document_and_exits_0():
    r = rt(Native())
    invoke(r, ["head", "ship", "abc"])
    r.providers.clock.t += 16 * 60
    doc = one_document(invoke(r, ["--format", "json", "alarm", "ack", "stall:head.ship:abc"]), models.AlarmAcks)
    assert doc.root == {"stall:head.ship:abc": r.providers.clock.now()}


def test_review_verdict_in_json_prints_one_document_and_exits_0(monkeypatch):
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    r = rt()
    digest = "e" * 64
    r.providers.store.save("runs.head.demo", "k", {"author": "builder-1", "steps": {"review": {"digest": digest}}})
    out = invoke(r, ["--format", "json", "review", "verdict", digest, "--approve", "--reviewer", "reviewer-1"])
    doc = one_document(out, models.Verdict)
    assert (doc.verdict, doc.reviewer, doc.at) == ("approve", "reviewer-1", r.providers.clock.now())
    assert r.providers.store.get_receipt("verdicts", digest)["verdict"] == "approve"


def test_review_verdict_with_a_head_is_write_once_per_reviewer_and_a_reject_blocks_every_head(monkeypatch):
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    r = rt()
    digest, head = "e" * 64, "a" * 40
    r.providers.store.save("runs.head.demo", "k", {"author": "builder-1", "steps": {"review": {"digest": digest}}})
    out = invoke(r, ["review", "verdict", digest, "--reject", "--reviewer", "reviewer-1", "--head", head])
    assert out.exit_code == 0, out.stdout + out.stderr
    again = invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1", "--head", head])
    assert again.exit_code != 0 and "cannot be changed" in again.stdout + again.stderr
    assert verdicts.head_verdict(r.providers.store, digest, head)["verdict"] == "reject"
    assert verdicts.head_verdict(r.providers.store, digest, "b" * 40)["verdict"] == "reject"  # another head: the reject still stands
    assert r.providers.store.get_receipt("verdicts", digest) is None


def _rejected(monkeypatch, head=""):
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    r = rt()
    digest = "e" * 64
    r.providers.store.save("runs.head.demo", "k", {"author": "builder-1", "steps": {"review": {"digest": digest}}})
    out = invoke(r, ["review", "verdict", digest, "--reject", "--reviewer", "reviewer-1", *(["--head", head] if head else [])])
    assert out.exit_code == 0, out.stdout + out.stderr
    return r, digest


def test_a_mistaken_reject_is_superseded_by_its_reviewer_and_a_fresh_verdict_counts(monkeypatch):
    """pfl5: the same reviewer supersedes only a reject, with a reason; the gate then reads the fresh verdict."""
    r, digest = _rejected(monkeypatch)
    store = r.providers.store
    done = invoke(r, ["review", "verdict", digest, "--supersede", "--reason", "rejected the wrong digest", "--reviewer", "reviewer-1"])
    assert done.exit_code == 0, done.stdout + done.stderr
    assert store.get_receipt("verdicts", digest)["verdict"] == "reject"  # the receipt stays: the audit trail
    assert verdicts.digest_verdict(store, digest) is None
    listed = invoke(r, ["review", "next"]).stdout
    assert "verdict reject (superseded: rejected the wrong digest)" in listed
    fresh = invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1"])
    assert fresh.exit_code == 0, fresh.stdout + fresh.stderr
    assert verdicts.digest_verdict(store, digest)["verdict"] == "approve"
    assert verdicts.require_independent(store, digest, [], "x")["verdict"] == "approve"
    again = invoke(r, ["review", "verdict", digest, "--supersede", "--reason", "twice", "--reviewer", "reviewer-1"])
    assert again.exit_code != 0 and "only a reject" in again.stdout + again.stderr


def test_supersede_refuses_another_reviewer_an_approve_and_a_missing_reason(monkeypatch):
    r, digest = _rejected(monkeypatch)
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-2")
    other = invoke(r, ["review", "verdict", digest, "--supersede", "--reason", "mine now", "--reviewer", "reviewer-2"])
    assert other.exit_code != 0 and "only reviewer-1" in other.stdout + other.stderr
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    assert invoke(r, ["review", "verdict", digest, "--supersede", "--reviewer", "reviewer-1"]).exit_code == 2
    assert invoke(r, ["review", "verdict", digest, "--supersede", "--approve", "--reason", "x", "--reviewer", "reviewer-1"]).exit_code == 2
    approved = "f" * 64
    r.providers.store.save("runs.head.demo", "k2", {"author": "builder-1", "steps": {"review": {"digest": approved}}})
    assert invoke(r, ["review", "verdict", approved, "--approve", "--reviewer", "reviewer-1"]).exit_code == 0
    no = invoke(r, ["review", "verdict", approved, "--supersede", "--reason", "x", "--reviewer", "reviewer-1"])
    assert no.exit_code != 0 and "only a reject" in no.stdout + no.stderr
    assert verdicts.digest_verdict(r.providers.store, digest)["verdict"] == "reject"


def test_a_superseded_head_reject_no_longer_blocks_and_the_reviewer_may_record_again(monkeypatch):
    head = "a" * 40
    r, digest = _rejected(monkeypatch, head)
    store = r.providers.store
    done = invoke(r, ["review", "verdict", digest, "--supersede", "--reason", "wrong head", "--reviewer", "reviewer-1", "--head", head])
    assert done.exit_code == 0, done.stdout + done.stderr
    assert verdicts.head_verdict(store, digest, "b" * 40) is None and verdicts.head_verdict(store, digest, head) is None
    assert invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1", "--head", head]).exit_code == 0
    assert verdicts.head_verdict(store, digest, head)["verdict"] == "approve"


def test_hosted_verdict_requires_exact_registration_and_a_different_reviewer(monkeypatch):
    r = rt()
    store = r.providers.store
    digest, head, scope = "e" * 64, "a" * 40, "operation-123"
    args = ["review", "verdict", digest, "--approve", "--head", head, "--scope", scope, "--reviewer"]
    assert invoke(r, [*args, "reader"]).exit_code == 2
    verdicts.register_scoped_proof(store, digest, head, scope, {"run_id": 7}, {"builder-1"})
    verdicts.need_check(store, digest, head, "sm check worktree")
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "builder-1")
    assert invoke(r, [*args, "reader"]).exit_code == 1
    assert invoke(r, [*args, "builder-1"]).exit_code == 1
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "coordinator")
    assert invoke(r, [*args, "coordinator"]).exit_code == 1
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reader")
    assert invoke(r, [*args, "reader"]).exit_code == 0
    assert verdicts.head_verdict(store, digest, head) is None
    assert verdicts.require_independent(store, digest, [], "", head=head, scope=scope)["scope"] == scope


def test_a_verdict_is_bound_to_the_session_identity_not_the_typed_reviewer_name(monkeypatch):
    r = rt()
    digest = "e" * 64
    store = r.providers.store
    store.save("runs.head.demo", "k", {"author": "builder-1", "steps": {"review": {"digest": digest}}})
    monkeypatch.delenv("STEUERMASCHINE_AGENT", raising=False)
    unset = invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1"])
    assert unset.exit_code == 1 and "STEUERMASCHINE_AGENT is unset" in unset.stderr
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "builder-1")  # the author records an approval under another name
    forged = invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1"])
    assert forged.exit_code == 1 and "STEUERMASCHINE_AGENT is builder-1, not --reviewer reviewer-1" in forged.stderr
    assert store.get_receipt("verdicts", digest) is None
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    assert invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1"]).exit_code == 0
    assert store.get_receipt("verdicts", digest)["reviewer"] == "reviewer-1"


def test_an_approve_of_a_digest_bound_to_a_head_needs_the_green_check_receipt_of_that_commit(monkeypatch):
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    r = rt()
    digest, head = "f" * 64, "a" * 40
    store = r.providers.store
    store.save("runs.head.demo", "k", {"author": "builder-1", "steps": {"review": {"digest": digest}}})
    verdicts.need_check(store, digest, head, "sm check ../wt")
    no = invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1"])
    assert no.exit_code == 1 and "no check receipt exists for exactly that commit" in no.stderr and "`sm check ../wt`" in no.stderr and head[:12] in no.stderr
    assert store.get_receipt("verdicts", digest) is None  # nothing was recorded
    verdicts.record_check(store, "b" * 40, {})  # another commit's receipt is not this head's
    assert invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1"]).exit_code == 1
    verdicts.record_check(store, head, {})
    assert invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1"]).exit_code == 0
    assert store.get_receipt("verdicts", digest)["verdict"] == "approve"


def test_an_approve_on_a_receipt_that_deferred_checks_to_ci_says_so(monkeypatch):
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    r = rt()
    digest, head = "f" * 64, "a" * 40
    store = r.providers.store
    store.save("runs.head.demo", "k", {"author": "builder-1", "steps": {"review": {"digest": digest}}})
    verdicts.need_check(store, digest, head, "sm check ../wt")
    verdicts.record_check(store, head, {"deferred": True, "ci_must_run": ["41 selected test files"]})
    done = invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1"])
    assert done.exit_code == 0 and "deferred to CI: 41 selected test files" in done.stdout and "not a full local run" in done.stdout
    assert verdicts.deferred_note(verdicts.check_receipt(store, head)[0]) == "deferred to CI: 41 selected test files"
    assert verdicts.deferred_note({"green": True}) == "" and verdicts.deferred_note(None) == ""


def test_an_approve_says_what_the_check_took_over_from_an_earlier_one(monkeypatch):
    """The receipt reads "mypy clean" also when that was half an hour ago in another run: the reviewer has to see it."""
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    r = rt()
    digest, head = "f" * 64, "a" * 40
    store = r.providers.store
    store.save("runs.head.demo", "k", {"author": "builder-1", "steps": {"review": {"digest": digest}}})
    verdicts.need_check(store, digest, head, "sm check ../wt")
    verdicts.record_check(store, head, {"taken_over": ["uv run mypy src/a.py"], "since": 1800000000.0})
    done = invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1"])
    assert done.exit_code == 0 and "not a full local run" not in done.stdout
    assert "1 command(s) taken over from an earlier check of this commit, the oldest from 2027-01-15 08:00 UTC: uv run mypy src/a.py" in done.stdout
    for nothing in (None, {}, {"taken_over": [], "since": 1.0}, {"taken_over": ["x"]}):
        assert verdicts.taken_over_note(nothing) == ""


def test_a_reject_needs_no_check_receipt(monkeypatch):
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    r = rt()
    digest = "f" * 64
    r.providers.store.save("runs.head.demo", "k", {"author": "builder-1", "steps": {"review": {"digest": digest}}})
    verdicts.need_check(r.providers.store, digest, "a" * 40, "sm check ../wt")
    assert invoke(r, ["review", "verdict", digest, "--reject", "--reviewer", "reviewer-1", "--notes", "wrong"]).exit_code == 0
    assert r.providers.store.get_receipt("verdicts", digest)["verdict"] == "reject"


def test_a_ci_change_verdict_needs_its_kind_a_model_and_notes(monkeypatch):
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "r1")
    r = rt()
    sha = "c" * 40
    r.providers.store.save("review.digests", sha, {"digest": sha, "authors": ["release-driver"], "sources": ["release ci_change"]})
    assert invoke(r, ["review", "verdict", sha, "--approve", "--reviewer", "r1", "--kind", "nope"]).exit_code == 2
    weak = invoke(r, ["review", "verdict", sha, "--approve", "--reviewer", "r1", "--kind", "ci_change"])
    assert weak.exit_code == 2 and "strong review" in weak.stderr
    out = invoke(r, ["--format", "json", "review", "verdict", sha, "--approve", "--reviewer", "r1", "--kind", "ci_change",
                     "--model", "opus", "--notes", "read .github/workflows/ci.yml"])
    assert one_document(out, models.Verdict).kind == "ci_change" and r.providers.store.get_receipt("verdicts", sha)["kind"] == "ci_change"


def test_a_focus_entry_whose_worktree_is_gone_is_dropped(tmp_path):
    r = rt(Native())
    r.providers.store.save("focus", "list", {str(tmp_path / "gone"): {"for": "1.0.0"}, str(tmp_path): {"for": "1.2.3"}, "1.2.3": {"for": ""}})
    assert "gone" not in invoke(r, ["focus", "list"]).stdout and "gone" not in invoke(r, ["go"]).stdout
    assert invoke(r, ["focus", "add", "1.2.4"]).exit_code == 0  # the next write takes it off the list for good
    assert list(r.providers.store.load("focus", "list")) == [str(tmp_path), "1.2.3", "1.2.4"]


def test_focus_add_and_done_in_json_print_one_document_and_exit_0():
    r = rt()
    doc = one_document(invoke(r, ["--format", "json", "focus", "add", "1.2.3", "--note", "cut"]), models.FocusList)
    assert "1.2.3" in doc.model_dump()
    doc = one_document(invoke(r, ["--format", "json", "focus", "done", "1.2.3"]), models.FocusList)
    assert doc.model_dump() == {}


def test_focus_and_alarm_ack_write_under_the_store_lock_and_wait_while_another_holds_it():
    r = rt(Native())
    store, seen = r.providers.store, []
    save = store.save
    store.save = lambda kind, key, data: (seen.append((kind, set(store.held))), save(kind, key, data))[1]
    assert invoke(r, ["focus", "add", "1.2.3"]).exit_code == 0 and invoke(r, ["focus", "done", "1.2.3"]).exit_code == 0
    assert seen == [("focus", {"focus.list"}), ("focus", {"focus.list"})]
    store.held.add("focus.list")
    for argv in (["focus", "add", "1.2.4"], ["focus", "done", "1.2.3"]):
        busy = invoke(r, argv)
        assert busy.exit_code == 75 and "another process is changing focus.list" in busy.stderr, argv
    assert (store.load("focus", "list") or {}) == {}
    store.held.discard("focus.list")
    invoke(r, ["head", "ship", "abc"])
    r.providers.clock.t += 16 * 60
    store.held.add("alarms.acks")
    assert invoke(r, ["alarm", "ack", "stall:head.ship:abc"]).exit_code == 75 and store.load("alarms", "acks") is None
    store.held.discard("alarms.acks")
    assert invoke(r, ["alarm", "ack", "stall:head.ship:abc"]).exit_code == 0 and seen[-1] == ("alarms", {"alarms.acks"})


class Locking(Demo):
    """A pipeline whose one step reports whether the writers' lock is held while it runs."""

    seen: list[bool] = []

    @hookimpl
    def sm_pipelines(self, settings):
        def probe(ctx):
            import fcntl

            from steuermaschine.config import state_home

            with (state_home() / "proj" / "writers.lock").open("a") as handle:
                try:
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)  # what `sm self migrate-state` takes
                    Locking.seen.append(False)
                except BlockingIOError:
                    Locking.seen.append(True)
            raise Wait("CI is running", "CI")

        return [Pipeline("release", "cut", "Cut one release.", [Step("probe", probe)], identify)]


def test_a_pipeline_run_holds_the_writers_lock_and_waits_while_a_promote_switches(tmp_path, monkeypatch):
    """C2 of the dod13 review: `sm release cut` and `sm head admit` are pipelines, not native commands; a run takes the
    writers' lock (shared) as a typed write does, and starts nothing while bin/promote or bin/rollback switches."""
    import os

    Locking.seen = []
    r = rt(Locking())
    assert invoke(r, ["release", "cut", "1.0"]).exit_code == 75 and Locking.seen == [True]
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".cache").mkdir()
    (tmp_path / ".cache" / "sm-promote-switch-pending").write_text(f"{os.getpid()} 2026-11-13T16:00:00Z\n")
    held = invoke(r, ["release", "cut", "1.0"])
    assert held.exit_code == 75 and "is switching the live sm" in held.stderr and Locking.seen == [True]  # the step did not run
    assert invoke(r, ["release", "cut", "1.0", "--plan"]).exit_code == 0 and Locking.seen == [True]  # a plan writes nothing: not held


def test_tools_gaps_wrapped_counts_the_commands_mounted_outside_the_native_contract():
    """R6 of the dod13 review: `--wrapped` is a count, not a constant. The demo mounts four plain Typer commands."""
    from steuermaschine.app import mounted_commands

    r = rt()
    assert sorted(mounted_commands(r)) == ["extra hi", "head mine", "head ship", "self config"]
    assert invoke(r, ["tools", "gaps", "--wrapped"]).stdout == "4\n"
    assert json.loads(invoke(r, ["--format", "json", "tools", "gaps"]).stdout)["wrapped"] == 4


def test_go_and_alarms_survive_a_waiting_run_record_without_pipeline_or_key():
    """ipee: a legacy record (no pipeline, no key) that is waiting must not crash bare sm or `sm alarm list`."""
    r = rt(Native())
    r.providers.store.save("runs.release.cut.replanned", "1.2.3", {"schema": 1, "status": "waiting", "waiting_since": 1, "label": "old"})
    listed = invoke(r, ["alarm", "list"])
    assert "stall:unknown:" in listed.stdout and "old has waited" in listed.stdout, listed
    assert "Traceback" not in invoke(r, ["go"]).stderr


def writers_lock_held() -> bool:
    """True when another holder has the project's writers' lock (shared): the exclusive try of `sm self migrate-state` fails."""
    import fcntl

    from steuermaschine.config import state_home

    with (state_home() / "proj" / "writers.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True


def test_the_core_writers_alarm_ack_and_review_verdict_hold_the_writers_lock(monkeypatch):
    """l6hk (g1 note 2): the core's own writers take the writers' lock as pipelines and native writes do."""
    monkeypatch.setenv("STEUERMASCHINE_AGENT", "reviewer-1")
    r = rt(Native())
    store, seen = r.providers.store, []
    save, put = store.save, store.put_receipt
    store.save = lambda kind, key, data: (seen.append((kind, writers_lock_held())), save(kind, key, data))[1]
    store.put_receipt = lambda kind, key, data: (seen.append((kind, writers_lock_held())), put(kind, key, data))[1]
    invoke(r, ["head", "ship", "abc"])
    r.providers.clock.t += 16 * 60
    seen.clear()
    assert invoke(r, ["alarm", "ack", "stall:head.ship:abc"]).exit_code == 0
    digest = "e" * 64
    save("runs.head.demo", "k", {"author": "builder-1", "steps": {"review": {"digest": digest}}})
    assert invoke(r, ["review", "verdict", digest, "--approve", "--reviewer", "reviewer-1"]).exit_code == 0
    assert seen == [("alarms", True), ("verdicts", True)]
