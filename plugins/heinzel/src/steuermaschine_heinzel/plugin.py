"""What steuermaschine-heinzel registers with the core, as hook implementations.

Every command is native (`native/<area>.py`, registered with `@native`); nothing here starts an old script.
What is not ported yet is listed by `sm tools gaps`, from the tool map in toolmap.py.
"""

from __future__ import annotations

from typing import Any, ClassVar

from pydantic import BaseModel, ConfigDict, Field

from steuermaschine import API_VERSION
from steuermaschine.hookspecs import hookimpl

from .native.affected import SelectSettings
from .native.agents import AgentsSettings
from .native.alarm_lib.asks import AskAlarmSettings
from .native.asks import AsksSettings
from .native.auto_review import AutoReviewSettings
from .native.backfill import BackfillSettings
from .native.briefs import BriefSettings
from .native.check import CheckSettings
from .native.ci_ops import CiOpsSettings
from .native.ci_read import CiSettings
from .native.combine import CombineSettings
from .native.coord import CoordSettings
from .native.daemon import DaemonSettings
from .native.dispatch import DispatchSettings
from .native.flakes import FlakesSettings
from .native.go import GoSettings
from .native.guards import GuardsSettings
from .native.handoff import HandoffSettings
from .native.leakwatch import LeakwatchSettings
from .native.loadguard import LoadguardSettings
from .native.rc_timer import RcTimerSettings
from .native.lock import LockSettings
from .native.loops import LoopsSettings
from .native.measure import MeasureSettings
from .native.merge_tier import MergeTierSettings
from .native.mini import MiniSettings
from .native.performance import PerformanceSettings
from .native.plugin_gallery import GallerySettings
from .native.preflight import PreflightSettings
from .native.queue import QueueSettings
from .native.queue_lib.red_builder import RedBuilderSettings
from .native.queue_lib.release_watch import ReleaseWatchSettings
from .native.queue_lib.stall_wake import StallWakeSettings
from .native.refill import RefillSettings
from .native.release_ios import IosSettings
from .native.release_lib.binding import ReleaseSettings
from .native.release_lib.tag_plugin import TagPluginSettings
from .native.runners_apply import RunnersApplySettings
from .native.ship import ShipSettings
from .native.skills import SkillsSettings
from .native.status import StatusSettings
from .native.suite import SuiteSettings
from .native.tick import TickSettings
from .native.train import TrainSettings
from .native.updater_hold import UpdaterHoldSettings
from .native.why import WhySettings


# Settings of an older sm -> the setting that does it today ("": nothing does). A file that names one still loads.
_RETIRED = {"release_train_notify": "alarm_notify"} | dict.fromkeys((
    "admission_nonconsumers_dir", "admission_nonconsumers_file", "admission_wait_max_minutes", "admission_wait_poll_seconds",
    "ci_classifier", "ci_classifier_dir", "ci_classifier_key", "ci_classifier_keychain_item", "ci_ops_bead_prefix", "ci_ops_beads_dir",
    "doc_checkpoint_end", "doc_checkpoint_lines", "doc_checkpoint_section", "preflight_output_dir", "preflight_plugins_repo",
    "go_packet_globs", "go_packet_hours", "queue_service_label", "release_assets_cache", "release_window_minutes", "skills_link_dirs", "skills_reference",
    "tick_bead_prefix", "tick_beads_dir", "velocity_cache_dir", "window_lease_minutes", "window_waiting_minutes"), "")


class HeinzelSettings(AgentsSettings, AskAlarmSettings, AsksSettings, AutoReviewSettings, BackfillSettings, BriefSettings, CheckSettings, CiOpsSettings, CiSettings, CombineSettings, CoordSettings, DaemonSettings, DispatchSettings, FlakesSettings, GallerySettings, GoSettings, GuardsSettings, HandoffSettings, IosSettings, LeakwatchSettings, LoadguardSettings, LockSettings, LoopsSettings, MeasureSettings, MergeTierSettings, MiniSettings, PerformanceSettings, PreflightSettings, QueueSettings, RcTimerSettings, RedBuilderSettings, RefillSettings, ReleaseSettings, ReleaseWatchSettings, RunnersApplySettings, SelectSettings, ShipSettings, SkillsSettings, StallWakeSettings, StatusSettings, SuiteSettings, TagPluginSettings, TickSettings, TrainSettings, UpdaterHoldSettings, WhySettings, BaseModel):
    """The table [heinzel]. Every field can also be set as SM_HEINZEL__<FIELD> in the environment.
    Each area adds its fields as a mixin in its own module and is listed in the bases here."""

    model_config = ConfigDict(extra="forbid")
    RETIRED: ClassVar[dict[str, str]] = _RETIRED
    repo: str = Field("helmut-hoffer-von-ankershoffen/heinzel", description="The core repository as OWNER/NAME.")
    sonar_project: str = Field("helmut-hoffer-von-ankershoffen_heinzel", description="The Sonar project key of the core repository.")
    sonar_projects: dict[str, str] = Field({}, description="The Sonar project key of each other repository, by OWNER/NAME "
                                           "(`sm head sonar PR --repo OWNER/NAME`); a repository not listed has no Sonar reading.")


CORE_SERVED = frozenset({"gate run", "gate status", "lim"})  # command paths the core's own commands serve now


class Heinzel:
    name = "heinzel"

    @hookimpl
    def sm_api_version(self) -> Any:
        return API_VERSION

    @hookimpl
    def sm_settings(self) -> Any:
        return HeinzelSettings

    @hookimpl
    def sm_native(self, settings: Any) -> Any:
        from . import native

        return native.commands()

    @hookimpl
    def sm_pipelines(self, settings: Any) -> Any:
        from .pipelines import pipelines

        return pipelines(settings)

    @hookimpl
    def sm_alarms(self, providers: Any, settings: Any) -> Any:
        from .native import alarm

        return alarm.recorded_alarms(providers, settings)

    @hookimpl
    def sm_banner(self, settings: Any) -> Any:
        """The first lines of bare `sm`: this Mac's role from config/hosts.toml, and the open bugs."""
        from .native import driver
        from .native.tasks_lib import export

        return [line for line in (driver.banner(settings), export.bugs(settings)) if line]

    @hookimpl
    def sm_go_items(self, providers: Any, settings: Any) -> Any:
        """The plugin's decision as ranked items for the core `go` frame (cxjm step one). Bare `sm` is still the plugin's
        own `go` until a golden test of it shows the frame's output identical; then the old command retires."""
        from .native import go

        return go.go_items(providers, settings)

    @hookimpl
    def sm_go_report(self, report: Any, providers: Any, settings: Any) -> None:
        """cxjm step two: the plugin's ALERT, ASIDE, STATE and UNKNOWN lines in the core frame. Bare `sm` stays the
        plugin's own `go` until the frame's output equals its golden."""
        from .native import go

        go.go_report(report, providers, settings)

    @hookimpl
    def sm_tool_map(self) -> Any:
        from .toolmap import ROWS

        return ROWS

    @hookimpl
    def sm_traps(self, settings: Any) -> Any:
        return {}

    @hookimpl
    def sm_provider_extras(self, settings: Any) -> Any:
        """What this project adds to the core's generic commands: the Mini's run lock policy (`sm gate`) and
        the directory of `sm lim`'s full outputs."""
        from steuermaschine.commands import gate, lim

        from .native import lock

        return {gate.POLICY: lock.policy, lim.DIRECTORY: settings.get("guards_lim_dir")}

    @hookimpl
    def sm_provided_units(self, settings: Any) -> Any:
        """zccq: the run lock policy handed to `gate run` is part of its review digest (lock.py and lock_lib)."""
        from steuermaschine.native import unit

        from .native import lock

        return [unit("gate run", lock.policy)]

    @hookimpl
    def sm_journal_migrate(self, providers: Any, settings: Any) -> Any:
        from . import state
        from .native import journal_view

        journals = getattr(providers.store, "journals", None)
        return [*journal_view.compact(journals), *journal_view.mirror(journals, state.dashboard_dir(settings), providers.clock.now())]

    @hookimpl
    def sm_state_moves(self, settings: Any, home: Any) -> Any:
        from . import state

        return state.moves(home)


plugin = Heinzel()
