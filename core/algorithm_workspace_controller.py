"""algorithm_workspace_controller.py — координатор algorithm WSP.

Controller створює WSP і делегує lifecycle/Replay/chart операції
WorkspaceRuntime без обходу RuntimeEngine/BrokerRuntimeService. RoadMap100
додає окремий Replay-only шлях для manual SL/TP modification та керування
``Крок``/``Тік`` у multi-resolution Replay. UI передає position id, нову ціну
або команду stepping controller-у, а paused-state, M1 chronology і virtual
execution перевіряє WorkspaceRuntime. Broker adapters з цих шляхів не
викликаються. Broker-history progress передається через neutral callback.
RoadMap109 додає мінімальний cached account-state route: після успішного BROKER
start controller переносить currency, equity та coverage-authorized IB daily
realized PnL лише з exact broker/account binding у WorkspaceRiskAccountSnapshot
без refresh або нового broker request.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Callable, Mapping, cast

from core.algorithm_workspace import (
    WORKSPACE_CONTROL_MODE_AUTO,
    WORKSPACE_CONTROL_MODE_SEMI,
    WORKSPACE_DATA_MODE_BROKER,
    WORKSPACE_STATE_RESTORED,
    WORKSPACE_STATE_STOPPED,
    AlgorithmWorkspace,
)
from core.session_repository import SessionRepository
from core.workspace_algorithm import WorkspaceAlgorithm
from core.workspace_broker_market import (
    RuntimeEngineWorkspaceMarketProvider,
)
from core.workspace_chart import WorkspaceChartSnapshot
from core.workspace_close_guard import WorkspaceCloseGuardResult
from core.workspace_history_download_settings import (
    WorkspaceHistoryDownloadSettings,
)
from core.workspace_history_export import (
    WorkspaceHistoryCsvExportResult,
    WorkspaceHistoryCsvWriter,
)
from core.workspace_market_event import (
    WorkspaceMarketEvent,
    normalize_market_timestamp,
)
from core.workspace_ownership import (
    WorkspaceOrderSnapshot,
    WorkspaceOwnedSnapshot,
    WorkspacePositionSnapshot,
)
from core.workspace_parameter_adapter import (
    WORKSPACE_ALGORITHM_PARAMETER_ADAPTER,
)
from core.workspace_parameters import WorkspaceAlgorithmParameters
from core.workspace_profit_guard import WorkspaceProfitProtectionDecision
from core.workspace_replay_settings import WorkspaceReplaySettings
from core.workspace_runtime import (
    WORKSPACE_STARTUP_PHASE_WAIT_BROKER,
    WorkspaceRuntime,
    WorkspaceRuntimeError,
)
from core.workspace_signal import WorkspaceSignalRecord
from engine.broker_position import (
    BrokerPositionSnapshot,
    broker_position_snapshot_confirms_flat,
)
from engine.ctrader_history import CTraderHistoryProgressCallback
from engine.ib_history import IBHistoryProgressCallback
from engine.risk.account_snapshot import WorkspaceRiskAccountSnapshot
from engine.risk.constants import RISK_DECISION_ALLOW
from engine.runtime_constants import WORKSPACE_REPLAY_SOURCE_CSV


class WorkspaceLayoutLockedError(RuntimeError):
    """Зміна workspace заборонена замком середовища."""


class AlgorithmWorkspaceController:
    """Координує model і SessionRepository."""

    def __init__(
        self,
        repository: SessionRepository | None = None,
        algorithm_factory: Callable[[str], WorkspaceAlgorithm] | None = None,
    ) -> None:
        self.repository = repository or SessionRepository()
        self._algorithm_factory = algorithm_factory
        self._runtime_engine: Any | None = None
        self._broker_market_provider: RuntimeEngineWorkspaceMarketProvider | None = None
        self._runtimes: dict[str, WorkspaceRuntime] = {}
        self._workspace_submission_identities: dict[
            tuple[str, str],
            tuple[str, str],
        ] = {}

    def set_runtime_engine(self, runtime_engine: Any | None) -> None:
        """Attach the shared engine used by read-only broker WSP feeds."""
        self._runtime_engine = runtime_engine
        self._broker_market_provider = (
            RuntimeEngineWorkspaceMarketProvider(runtime_engine)
            if runtime_engine is not None
            else None
        )
        for runtime in self._runtimes.values():
            runtime.set_broker_market_provider(self._broker_market_provider)

    def advance_workspace_broker_market(
        self,
        workspace_uid: str,
    ) -> WorkspaceMarketEvent | None:
        """Poll one changed Live Read-only event for the selected WSP."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        if (
            not getattr(runtime, "_market_data_only", False)
            and runtime.risk_account_snapshot is None
        ):
            self.sync_workspace_risk_account_snapshot(workspace_uid)
        return runtime.advance_broker_market()

    def restore_workspaces(self) -> list[AlgorithmWorkspace]:
        """Відновити workspaces; кожен буде у стані RESTORED."""
        return self.repository.load_ordered_workspaces()

    def ensure_workspace_runtime(
        self,
        workspace_uid: str,
    ) -> WorkspaceRuntime:
        """Return one volatile runtime instance for the requested WSP."""
        runtime = self._runtimes.get(workspace_uid)
        if runtime is not None:
            return runtime

        workspace = self.repository.load_workspace(workspace_uid)
        runtime = self._build_workspace_runtime(workspace)
        self._runtimes[workspace.workspace_uid] = runtime
        return runtime

    def attach_workspace_runtime(
        self,
        workspace: AlgorithmWorkspace,
    ) -> WorkspaceRuntime:
        """Create a runtime from an already loaded/new workspace model."""
        runtime = self._runtimes.get(workspace.workspace_uid)
        if runtime is not None:
            return runtime
        runtime = self._build_workspace_runtime(workspace)
        self._runtimes[workspace.workspace_uid] = runtime
        return runtime

    def workspace_runtime(self, workspace_uid: str) -> WorkspaceRuntime | None:
        """Return the existing runtime without creating it."""
        return self._runtimes.get(workspace_uid)

    def _build_workspace_runtime(
        self,
        workspace: AlgorithmWorkspace,
    ) -> WorkspaceRuntime:
        """Create one volatile runtime and finish safe Session restore."""
        runtime = WorkspaceRuntime(
            workspace,
            algorithm_factory=self._algorithm_factory,
            broker_market_provider=self._broker_market_provider,
            signal_record_observer=self._persist_workspace_trade_after_risk_allow,
        )
        runtime.complete_restore()
        return runtime

    def _persist_workspace_trade_after_risk_allow(
        self,
        record: WorkspaceSignalRecord,
    ) -> None:
        """Persist one causal Workspace trade after BROKER risk ALLOW."""
        if (
            not record.accepted
            or record.source_mode != WORKSPACE_DATA_MODE_BROKER
            or record.risk_decision != RISK_DECISION_ALLOW
        ):
            return

        runtime = self._runtimes.get(record.workspace_uid)
        if runtime is None:
            raise RuntimeError(
                "Workspace runtime is unavailable for post-risk persistence"
            )
        control_mode = runtime.context.control_mode
        if control_mode == WORKSPACE_CONTROL_MODE_AUTO:
            execution_state = "READY_FOR_SUBMISSION"
        elif control_mode == WORKSPACE_CONTROL_MODE_SEMI:
            execution_state = "PENDING_CONFIRMATION"
        else:
            return

        runtime_engine = self._runtime_engine
        repository = getattr(runtime_engine, "repository", None)
        create_trade = getattr(repository, "create_trade", None)
        if not callable(create_trade):
            raise RuntimeError(
                "Runtime trade repository is unavailable for Workspace execution"
            )
        account_id = str(record.account_id or "").strip()
        if not account_id:
            raise RuntimeError("Workspace BROKER trade persistence requires account_id")
        approved_volume = record.approved_volume
        if approved_volume is None or approved_volume <= 0.0:
            raise RuntimeError(
                "Workspace BROKER trade persistence requires approved_volume"
            )

        trade_uid_value = create_trade(
            broker=record.broker,
            account_id=account_id,
            symbol=record.symbol,
            side=record.direction,
            volume=approved_volume,
            source="WORKSPACE",
            workspace_uid=record.workspace_uid,
            signal_uid=record.signal_uid,
            execution_origin="WORKSPACE",
            control_mode=control_mode,
            execution_state=execution_state,
        )
        trade_uid = str(trade_uid_value).strip()
        get_trade_chain = getattr(repository, "get_trade_chain", None)
        create_order_plan = getattr(repository, "create_order_plan", None)
        if not callable(get_trade_chain) or not callable(create_order_plan):
            raise RuntimeError(
                "Runtime order-plan repository is unavailable for Workspace execution"
            )
        trade_chain_value: object = get_trade_chain(trade_uid)
        trade_chain = cast(Mapping[str, Any], trade_chain_value)
        workspace_plans = [
            plan
            for plan in trade_chain.get("order_plans", [])
            if str(plan.get("source") or "").strip().upper() == "WORKSPACE"
        ]
        if len(workspace_plans) > 1:
            raise RuntimeError(
                "Workspace trade has duplicate persisted execution plans"
            )
        if workspace_plans:
            plan = workspace_plans[0]
            expected = {
                "order_type": "MARKET",
                "side": record.direction,
                "volume": float(approved_volume),
                "stop_loss": record.stop_loss,
            }
            mismatches = [
                field
                for field, expected_value in expected.items()
                if plan.get(field) != expected_value
            ]
            if mismatches:
                raise RuntimeError(
                    "Workspace execution plan conflicts with persisted plan: "
                    + ", ".join(mismatches)
                )
            order_plan_uid = str(plan.get("order_plan_uid") or "").strip()
            self._remember_workspace_submission_identity(
                record.workspace_uid,
                record.signal_uid,
                trade_uid,
                order_plan_uid,
            )
            self._submit_workspace_auto_after_same_call_flat(record)
            return
        order_plan_uid_value = create_order_plan(
            trade_uid=trade_uid,
            order_type="MARKET",
            side=record.direction,
            volume=approved_volume,
            source="WORKSPACE",
            stop_loss=record.stop_loss,
        )
        order_plan_uid = str(order_plan_uid_value).strip()
        self._remember_workspace_submission_identity(
            record.workspace_uid,
            record.signal_uid,
            trade_uid,
            order_plan_uid,
        )
        self._submit_workspace_auto_after_same_call_flat(record)

    def _remember_workspace_submission_identity(
        self,
        workspace_uid: str,
        signal_uid: str,
        trade_uid: str,
        order_plan_uid: str,
    ) -> None:
        """Утримати exact persisted Trade/OrderPlan identity для WSP signal."""
        key = (
            str(workspace_uid or "").strip(),
            str(signal_uid or "").strip(),
        )
        identity = (
            str(trade_uid or "").strip(),
            str(order_plan_uid or "").strip(),
        )
        if not all(key) or not all(identity):
            raise RuntimeError(
                "Workspace submission identity requires causal and persisted UIDs"
            )
        existing = self._workspace_submission_identities.get(key)
        if existing is not None and existing != identity:
            raise RuntimeError(
                "Workspace signal conflicts with retained submission identity"
            )
        self._workspace_submission_identities[key] = identity

    def _workspace_submission_identity_for_signal(
        self,
        workspace_uid: str,
        signal_uid: str,
    ) -> tuple[str, str] | None:
        """Повернути retained trade_uid/order_plan_uid без broker submission."""
        key = (
            str(workspace_uid or "").strip(),
            str(signal_uid or "").strip(),
        )
        return self._workspace_submission_identities.get(key)

    def workspace_same_call_position_snapshot_confirms_flat(
        self,
        workspace_uid: str,
    ) -> bool:
        """Перевірити exact broker flat на новому snapshot у цьому виклику."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        if runtime.context.data_mode != WORKSPACE_DATA_MODE_BROKER:
            return False
        if runtime.context.control_mode != WORKSPACE_CONTROL_MODE_AUTO:
            return False

        runtime_engine = self._runtime_engine
        get_snapshot = getattr(
            runtime_engine,
            "get_workspace_broker_positions_snapshot",
            None,
        )
        if not callable(get_snapshot):
            return False
        get_snapshot = cast(
            Callable[[str, str], BrokerPositionSnapshot],
            get_snapshot,
        )

        broker = str(runtime.context.broker or "").strip().upper()
        account_id = str(runtime.context.account_id or "").strip()
        symbol = str(runtime.context.symbol or "").strip()
        if not broker or not account_id or not symbol:
            return False

        request_started_utc = datetime.now(UTC)
        try:
            snapshot = get_snapshot(broker, account_id)
        except Exception:  # noqa
            return False
        evaluated_utc = datetime.now(UTC)
        same_call_max_age = evaluated_utc - request_started_utc
        if same_call_max_age.total_seconds() <= 0.0:
            return False

        return broker_position_snapshot_confirms_flat(
            snapshot,
            broker=broker,
            account_id=account_id,
            symbol=symbol,
            now_utc=evaluated_utc,
            max_age=same_call_max_age,
        )

    def _submit_workspace_auto_after_same_call_flat(
        self,
        record: WorkspaceSignalRecord,
    ) -> None:
        """Відправити AUTO plan лише після нового confirmed-flat snapshot."""
        runtime = self._runtimes.get(record.workspace_uid)
        if runtime is None:
            raise RuntimeError(
                "Workspace runtime is unavailable for AUTO submission"
            )
        if runtime.context.control_mode != WORKSPACE_CONTROL_MODE_AUTO:
            return

        identity = self._workspace_submission_identity_for_signal(
            record.workspace_uid,
            record.signal_uid,
        )
        if identity is None:
            raise RuntimeError(
                "Workspace AUTO submission identity is unavailable"
            )
        if not self.workspace_same_call_position_snapshot_confirms_flat(
            record.workspace_uid
        ):
            return

        submit = getattr(
            self._runtime_engine,
            "submit_workspace_execution_plan",
            None,
        )
        if not callable(submit):
            raise RuntimeError(
                "Runtime Workspace submission method is unavailable"
            )
        trade_uid, order_plan_uid = identity
        submit(
            trade_uid,
            order_plan_uid,
            reverse_required=True,
            confirmed_flat=True,
        )

    def begin_workspace_market_data_only_start(
        self,
        workspace_uid: str,
    ) -> WorkspaceRuntime:
        """Запустити окремий read-only DEMO feed без алгоритму."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        runtime.begin_market_data_only_start()
        return runtime

    def complete_workspace_market_data_only_start(
        self,
        workspace_uid: str,
    ) -> WorkspaceRuntime:
        """Завершити тільки явний Market Data Only startup без risk sync."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        if not getattr(runtime, "_market_data_only", False):
            raise WorkspaceRuntimeError("Market Data Only start was not requested")
        runtime.complete_start()
        return runtime

    def begin_workspace_runtime_start(
        self,
        workspace_uid: str,
    ) -> WorkspaceRuntime:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        runtime.begin_start()
        return runtime

    def complete_workspace_runtime_start(
        self,
        workspace_uid: str,
    ) -> WorkspaceRuntime:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        runtime.complete_start()
        self.sync_workspace_risk_account_snapshot(workspace_uid)
        return runtime

    def sync_attached_broker_risk_account_snapshots(
        self,
        broker: str,
    ) -> dict[str, WorkspaceRiskAccountSnapshot | None]:
        """Оновити attached BROKER risk snapshots із cached/durable sources."""
        broker_name = str(broker or "").strip().upper()
        if not broker_name:
            return {}

        results: dict[str, WorkspaceRiskAccountSnapshot | None] = {}
        for workspace_uid, runtime in tuple(self._runtimes.items()):
            if runtime.context.data_mode != WORKSPACE_DATA_MODE_BROKER:
                continue
            if runtime.context.broker != broker_name:
                continue
            if getattr(runtime, "_market_data_only", False):
                continue
            results[workspace_uid] = self.sync_workspace_risk_account_snapshot(
                workspace_uid
            )
        return results

    def sync_workspace_risk_account_snapshot(
        self,
        workspace_uid: str,
    ) -> WorkspaceRiskAccountSnapshot | None:
        """Прокинути exact-binding cached BROKER account state у WSP risk."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        if runtime.context.data_mode != WORKSPACE_DATA_MODE_BROKER:
            return runtime.risk_account_snapshot
        if runtime.context.startup_phase == WORKSPACE_STARTUP_PHASE_WAIT_BROKER:
            runtime.clear_risk_account_snapshot(
                "broker connection is unavailable",
            )
            return None
        account_state = self._cached_workspace_account_state(
            runtime.context.broker,
        )
        if account_state is None:
            runtime.clear_risk_account_snapshot(
                "cached broker account state is unavailable",
            )
            return None
        state_broker = (
            str(getattr(account_state, "broker_name", "") or "").strip().upper()
        )
        state_account_id = str(getattr(account_state, "account_id", "") or "").strip()
        bound_account_id = str(runtime.context.account_id or "").strip()
        if (
            state_broker != runtime.context.broker
            or state_account_id != bound_account_id
        ):
            runtime.clear_risk_account_snapshot(
                "cached broker account binding does not match workspace",
            )
            return None
        snapshot_value = (
            str(getattr(account_state, "snapshot_utc", "") or "").strip()
            or datetime.now(UTC)
        )
        snapshot_utc = normalize_market_timestamp(snapshot_value)
        daily_realized_pnl = None
        open_positions_count = None
        if runtime.context.broker == "IB":
            shared_watermark = self._ib_risk_shared_durable_watermark(
                account_id=bound_account_id,
                cached_account_utc=snapshot_utc,
            )
            if shared_watermark is not None:
                snapshot_utc = shared_watermark
                daily_realized_pnl = self._ib_daily_realized_pnl_for_snapshot(
                    account_id=bound_account_id,
                    evaluation_utc=snapshot_utc,
                )
                open_positions_count = (
                    self._ib_open_positions_count_for_snapshot(
                        account_id=bound_account_id,
                        workspace_uid=runtime.context.workspace_uid,
                        evaluation_utc=snapshot_utc,
                    )
                )
        return runtime.set_risk_account_snapshot(
            WorkspaceRiskAccountSnapshot(
                snapshot_utc=snapshot_utc,
                workspace_uid=runtime.context.workspace_uid,
                broker=runtime.context.broker,
                account_id=runtime.context.account_id,
                source_mode=runtime.context.data_mode,
                equity=getattr(account_state, "equity", None),
                daily_realized_pnl=daily_realized_pnl,
                open_positions_count=open_positions_count,
                currency=getattr(account_state, "currency", None),
                binding_verified=True,
                synthetic=False,
            )
        )

    def _ib_risk_shared_durable_watermark(
        self,
        *,
        account_id: str,
        cached_account_utc: datetime,
    ) -> datetime | None:
        """Прочитати causal IB watermark без broker request."""
        reader = getattr(
            self._runtime_engine,
            "read_ib_risk_shared_durable_watermark",
            None,
        )
        if not callable(reader):
            return None
        try:
            value = reader(
                account_id=account_id,
                cached_account_utc=cached_account_utc,
            )
        except Exception:  # noqa
            return None
        if not isinstance(value, datetime):
            return None
        if value.tzinfo is None or value.utcoffset() is None:
            return None
        return value.astimezone(UTC)

    def _ib_daily_realized_pnl_for_snapshot(
        self,
        *,
        account_id: str,
        evaluation_utc: datetime,
    ) -> float | None:
        """Прочитати coverage-authorized durable IB PnL без broker request."""
        reader = getattr(
            self._runtime_engine,
            "read_ib_daily_realized_pnl_snapshot",
            None,
        )
        if not callable(reader):
            return None
        try:
            result = reader(
                account_id=account_id,
                evaluation_utc=evaluation_utc,
            )
        except Exception:  # noqa
            return None
        if getattr(result, "success", False) is not True:
            return None
        value = getattr(result, "daily_realized_pnl", None)
        return None if value is None else float(value)

    def _ib_open_positions_count_for_snapshot(
        self,
        *,
        account_id: str,
        workspace_uid: str,
        evaluation_utc: datetime,
    ) -> int | None:
        """Прочитати authority-gated workspace IB count без broker request."""
        reader = getattr(
            self._runtime_engine,
            "read_ib_workspace_open_positions_count",
            None,
        )
        if not callable(reader):
            return None
        try:
            value = reader(
                account_id=account_id,
                workspace_uid=workspace_uid,
                evaluation_utc=evaluation_utc,
            )
        except Exception:  # noqa
            return None
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    def _cached_workspace_account_state(self, broker: str) -> object | None:
        """Прочитати broker cache без refresh або прямого adapter call."""
        runtime_engine = self._runtime_engine
        if runtime_engine is None:
            return None
        normalized_broker = str(broker or "").strip().upper()
        if normalized_broker == "IB":
            service = getattr(runtime_engine, "ib_runtime_service", None)
        elif normalized_broker == "CTRADER":
            service = getattr(runtime_engine, "ctrader_runtime_service", None)
        else:
            return None
        getter = getattr(service, "get_account_state", None)
        if not callable(getter):
            return None
        return getter()

    def begin_workspace_runtime_stop(
        self,
        workspace_uid: str,
    ) -> WorkspaceRuntime:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        runtime.begin_stop()
        return runtime

    def complete_workspace_runtime_stop(
        self,
        workspace_uid: str,
    ) -> WorkspaceRuntime:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        runtime.complete_stop()
        return runtime

    def toggle_workspace_replay_pause(self, workspace_uid: str) -> bool:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.toggle_replay_pause()

    def modify_workspace_replay_position_protection(
        self,
        workspace_uid: str,
        position_id: str,
        field_name: str,
        price: float,
        *,
        source: str = "CHART_DRAG",
    ) -> WorkspaceOwnedSnapshot:
        """Делегувати manual SL/TP change тільки у WSP Replay runtime."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.modify_replay_position_protection(
            position_id,
            field_name,
            price,
            source=source,
        )

    def step_workspace_replay(
        self,
        workspace_uid: str,
    ) -> WorkspaceMarketEvent | None:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.step_replay()

    def step_workspace_replay_strategy_bar(
        self,
        workspace_uid: str,
    ) -> WorkspaceMarketEvent | None:
        """Зробити UI strategy Step із паузою перед M1 execution window."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.step_replay_strategy_bar()

    def step_workspace_replay_tick(
        self,
        workspace_uid: str,
    ) -> WorkspaceMarketEvent | None:
        """Обробити один найдрібніший execution event paused Replay."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.step_replay_tick()

    def set_workspace_replay_speed(
        self,
        workspace_uid: str,
        speed: int,
    ) -> WorkspaceRuntime:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        runtime.set_replay_speed(speed)
        workspace = self.repository.load_workspace(workspace_uid)
        workspace.replay_settings["speed"] = runtime.replay_settings["speed"]
        self.repository.save_workspace(workspace)
        return runtime

    def advance_workspace_replay(
        self,
        workspace_uid: str,
        *,
        max_events: int | None = None,
    ) -> list[WorkspaceMarketEvent]:
        """Advance one bounded UI chunk while preserving configured Replay speed."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.advance_replay(max_events=max_events)

    def workspace_chart_snapshot(
        self,
        workspace_uid: str,
    ) -> WorkspaceChartSnapshot:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.chart_snapshot()

    def set_workspace_chart_visible_count(
        self,
        workspace_uid: str,
        visible_count: int,
    ) -> WorkspaceChartSnapshot:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.set_chart_visible_count(visible_count)

    def scroll_workspace_chart_to(
        self,
        workspace_uid: str,
        visible_start: int,
    ) -> WorkspaceChartSnapshot:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.scroll_chart_to(visible_start)

    def scroll_workspace_chart_to_timestamp(
        self,
        workspace_uid: str,
        timestamp: datetime,
        *,
        exact: bool = True,
    ) -> WorkspaceChartSnapshot:
        """Перейти до signal bar або strategy bar, що містить entry."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.scroll_chart_to_timestamp(timestamp, exact=exact)

    def scroll_workspace_chart_to_latest(
        self,
        workspace_uid: str,
    ) -> WorkspaceChartSnapshot:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.scroll_chart_to_latest()

    def set_workspace_runtime_snapshot(
        self,
        workspace_uid: str,
        *,
        active_orders_count: int = 0,
        positions_count: int = 0,
        current_profit: float = 0.0,
        peak_profit: float = 0.0,
    ) -> WorkspaceRuntime:
        runtime = self.ensure_workspace_runtime(workspace_uid)
        runtime.context.set_runtime_snapshot(
            active_orders_count=active_orders_count,
            positions_count=positions_count,
            current_profit=current_profit,
            peak_profit=peak_profit,
        )
        return runtime

    def set_workspace_owned_snapshots(
        self,
        workspace_uid: str,
        *,
        order_rows: Iterable[WorkspaceOrderSnapshot | Mapping[str, Any]],
        position_rows: Iterable[WorkspacePositionSnapshot | Mapping[str, Any]],
    ) -> WorkspaceOwnedSnapshot:
        """Filter shared rows through the exact WSP ownership boundary."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.apply_owned_snapshots(order_rows, position_rows)

    def workspace_profit_protection_decisions(
        self,
        workspace_uid: str,
    ) -> tuple[WorkspaceProfitProtectionDecision, ...]:
        """Return current WSP-local HOLD/CLOSE decisions."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.profit_protection_decisions()

    def workspace_close_guard(
        self,
        workspace_uid: str,
    ) -> WorkspaceCloseGuardResult:
        """Return the exact controller-level WSP close decision."""
        runtime = self.ensure_workspace_runtime(workspace_uid)
        return runtime.close_guard_result()

    def remove_workspace_runtime(self, workspace_uid: str) -> None:
        """Drop volatile WSP state without touching persisted Session data."""
        self._runtimes.pop(workspace_uid, None)

    def clear_workspace_runtimes(self) -> None:
        """Drop all volatile runtimes during a full Session UI restore."""
        self._runtimes.clear()

    def create_workspace(
        self,
        *,
        broker: str,
        account_id: str | None,
        symbol: str,
        timeframe: str,
        algorithm: str,
        display_name: str | None = None,
        data_mode: str = WORKSPACE_DATA_MODE_BROKER,
        account_mode: str | None = None,
        control_mode: str = WORKSPACE_CONTROL_MODE_SEMI,
        parameters: dict[str, Any] | None = None,
        risk_settings: dict[str, Any] | None = None,
        profit_protection: dict[str, Any] | None = None,
        replay_settings: dict[str, Any] | None = None,
        history_download_settings: dict[str, Any] | None = None,
        indicator_profile_bindings: dict[str, Any] | None = None,
        ui_state: dict[str, Any] | None = None,
    ) -> AlgorithmWorkspace:
        """Створити workspace, файл і запис у manifest."""
        manifest = self.repository.load_manifest()
        self._require_unlocked(manifest)

        workspace = AlgorithmWorkspace.create(
            broker=broker,
            account_id=account_id,
            symbol=symbol,
            timeframe=timeframe,
            algorithm=algorithm,
            display_name=display_name,
            data_mode=data_mode,
            account_mode=account_mode,
            control_mode=control_mode,
            parameters=parameters,
            risk_settings=risk_settings,
            profit_protection=profit_protection,
            replay_settings=replay_settings,
            history_download_settings=history_download_settings,
            indicator_profile_bindings=indicator_profile_bindings,
            ui_state=ui_state,
        )
        workspace.display_name = self._make_unique_name(
            workspace.display_name,
            self.restore_workspaces(),
        )

        self.repository.save_workspace(workspace)
        manifest["workspace_order"].append(workspace.workspace_uid)
        manifest["active_workspace_uid"] = workspace.workspace_uid
        self.repository.save_manifest(manifest)
        return workspace

    def rename_workspace(
        self,
        workspace_uid: str,
        display_name: str,
    ) -> AlgorithmWorkspace:
        """Перейменувати workspace до першого Start."""
        manifest = self.repository.load_manifest()
        self._require_unlocked(manifest)

        workspace = self.repository.load_workspace(workspace_uid)
        existing = [
            item
            for item in self.restore_workspaces()
            if item.workspace_uid != workspace.workspace_uid
        ]
        unique_name = self._make_unique_name(display_name.strip(), existing)
        workspace.set_display_name(unique_name)
        self.repository.save_workspace(workspace)
        return workspace

    def load_workspace(self, workspace_uid: str) -> AlgorithmWorkspace:
        """Load one persisted WSP configuration without creating runtime."""
        return self.repository.load_workspace(workspace_uid)

    def update_workspace_parameters(
        self,
        workspace_uid: str,
        values: WorkspaceAlgorithmParameters,
        *,
        schema_updates: Mapping[str, object] | None = None,
        indicator_profile_bindings: Mapping[str, object] | None = None,
    ) -> AlgorithmWorkspace:
        """Persist one WSP parameter set only while its runtime is stopped."""
        runtime = self._runtimes.get(workspace_uid)
        if runtime is not None and runtime.context.runtime_state not in {
            WORKSPACE_STATE_STOPPED,
            WORKSPACE_STATE_RESTORED,
        }:
            raise WorkspaceRuntimeError(
                "Cannot change workspace parameters while runtime is active"
            )

        workspace = self.repository.load_workspace(workspace_uid)
        if schema_updates is None:
            storage = WORKSPACE_ALGORITHM_PARAMETER_ADAPTER.merge_legacy_values(
                workspace,
                values,
            )
        else:
            storage = WORKSPACE_ALGORITHM_PARAMETER_ADAPTER.merge_dialog_values(
                workspace,
                values,
                schema_updates,
            )
        workspace.set_algorithm_configuration(
            parameters=storage.parameters,
            risk_settings=storage.risk_settings,
            profit_protection=storage.profit_protection,
        )
        if indicator_profile_bindings is not None:
            workspace.set_indicator_profile_bindings(dict(indicator_profile_bindings))
        self.repository.save_workspace(workspace)
        self.remove_workspace_runtime(workspace_uid)
        return workspace

    def update_workspace_replay_settings(
        self,
        workspace_uid: str,
        values: WorkspaceReplaySettings,
    ) -> AlgorithmWorkspace:
        """Persist one WSP Replay source only while runtime is stopped."""
        runtime = self._runtimes.get(workspace_uid)
        if runtime is not None and runtime.context.runtime_state not in {
            WORKSPACE_STATE_STOPPED,
            WORKSPACE_STATE_RESTORED,
        }:
            raise WorkspaceRuntimeError(
                "Cannot change Replay settings while runtime is active"
            )

        workspace = self.repository.load_workspace(workspace_uid)
        if values.source_type == WORKSPACE_REPLAY_SOURCE_CSV:
            resolved_path = values.require_existing_csv()
            values = replace(values, file_path=str(resolved_path))
        workspace.set_replay_settings(values.merge_settings(workspace.replay_settings))
        self.repository.save_workspace(workspace)
        self.remove_workspace_runtime(workspace_uid)
        return workspace

    def update_workspace_history_download_settings(
        self,
        workspace_uid: str,
        values: WorkspaceHistoryDownloadSettings,
    ) -> AlgorithmWorkspace:
        """Persist broker-history download settings while runtime is stopped."""
        runtime = self._runtimes.get(workspace_uid)
        if runtime is not None and runtime.context.runtime_state not in {
            WORKSPACE_STATE_STOPPED,
            WORKSPACE_STATE_RESTORED,
        }:
            raise WorkspaceRuntimeError(
                "Cannot change history download settings while runtime is active"
            )

        workspace = self.repository.load_workspace(workspace_uid)
        workspace.set_history_download_settings(
            values.merge_settings(workspace.history_download_settings)
        )
        self.repository.save_workspace(workspace)
        return workspace

    def download_workspace_ctrader_history(
        self,
        workspace_uid: str,
        runtime_engine: Any,
        start_utc: datetime,
        end_utc: datetime,
        *,
        history_root: str | None = None,
        progress_callback: CTraderHistoryProgressCallback | None = None,
    ) -> WorkspaceHistoryCsvExportResult:
        """Download cTrader bars and write one canonical Replay CSV."""
        runtime = self._runtimes.get(workspace_uid)
        if runtime is not None and runtime.context.runtime_state not in {
            WORKSPACE_STATE_STOPPED,
            WORKSPACE_STATE_RESTORED,
        }:
            raise WorkspaceRuntimeError(
                "Cannot download history while WSP runtime is active"
            )

        workspace = self.repository.load_workspace(workspace_uid)
        if workspace.broker != "CTRADER":
            raise WorkspaceRuntimeError(
                "Historical download is currently implemented for cTrader"
            )
        if runtime_engine is None:
            raise WorkspaceRuntimeError("RuntimeEngine is not connected")

        result = runtime_engine.download_ctrader_historical_bars(
            symbol_name=workspace.symbol,
            timeframe=workspace.timeframe,
            start_utc=start_utc,
            end_utc=end_utc,
            progress_callback=progress_callback,
        )
        writer = WorkspaceHistoryCsvWriter(history_root)
        return writer.write_ctrader(result)

    def download_workspace_ib_history(
        self,
        workspace_uid: str,
        runtime_engine: Any,
        start_utc: datetime,
        end_utc: datetime,
        *,
        history_root: str | None = None,
        progress_callback: IBHistoryProgressCallback | None = None,
    ) -> WorkspaceHistoryCsvExportResult:
        """Download IB bars and write one canonical Replay CSV."""
        runtime = self._runtimes.get(workspace_uid)
        if runtime is not None and runtime.context.runtime_state not in {
            WORKSPACE_STATE_STOPPED,
            WORKSPACE_STATE_RESTORED,
        }:
            raise WorkspaceRuntimeError(
                "Cannot download history while WSP runtime is active"
            )

        workspace = self.repository.load_workspace(workspace_uid)
        if workspace.broker != "IB":
            raise WorkspaceRuntimeError(
                "Historical download is available only for an IB WSP"
            )
        if runtime_engine is None:
            raise WorkspaceRuntimeError("RuntimeEngine is not connected")

        result = runtime_engine.download_ib_historical_bars(
            symbol_name=workspace.symbol,
            timeframe=workspace.timeframe,
            start_utc=start_utc,
            end_utc=end_utc,
            progress_callback=progress_callback,
        )
        writer = WorkspaceHistoryCsvWriter(history_root)
        return writer.write_ib(result)

    def update_workspace_modes(
        self,
        workspace_uid: str,
        *,
        data_mode: str,
        control_mode: str,
    ) -> AlgorithmWorkspace:
        """Зберегти фактичні data/control режими конкретного WSP."""
        runtime = self._runtimes.get(workspace_uid)
        if runtime is not None and runtime.context.runtime_state not in {
            WORKSPACE_STATE_STOPPED,
            WORKSPACE_STATE_RESTORED,
        }:
            raise WorkspaceRuntimeError(
                "Cannot change workspace modes while runtime is active"
            )

        workspace = self.repository.load_workspace(workspace_uid)
        if runtime is not None:
            workspace.runtime_state = runtime.context.runtime_state
        workspace.set_modes(
            data_mode=data_mode,
            control_mode=control_mode,
        )
        self.repository.save_workspace(workspace)
        self.remove_workspace_runtime(workspace_uid)
        return workspace

    def update_workspace_ui_state(
        self,
        workspace_uid: str,
        ui_state: dict[str, Any],
    ) -> AlgorithmWorkspace:
        """Зберегти geometry, стан вікна та активну панель WSP."""
        workspace = self.repository.load_workspace(workspace_uid)
        workspace.set_ui_state(ui_state)
        self.repository.save_workspace(workspace)
        return workspace

    def mark_workspace_started_once(
        self,
        workspace_uid: str,
    ) -> AlgorithmWorkspace:
        """Зафіксувати перший запуск без відновлення RUNNING."""
        workspace = self.repository.load_workspace(workspace_uid)
        workspace.mark_started_once()
        self.repository.save_workspace(workspace)
        return workspace

    def delete_workspace(self, workspace_uid: str) -> str | None:
        """Видалити WSP і повернути UID сусіднього активного workspace."""
        manifest = self.repository.load_manifest()
        self._require_unlocked(manifest)

        workspace = self.repository.load_workspace(workspace_uid)
        runtime = self._runtimes.get(workspace.workspace_uid)
        if runtime is not None:
            close_result = runtime.close_guard_result()
            if not close_result.allowed:
                raise WorkspaceRuntimeError(
                    "Cannot close workspace: "
                    f"{close_result.primary_reason or 'unknown blocker'}"
                )
        workspace_order = list(manifest["workspace_order"])
        try:
            removed_index = workspace_order.index(workspace.workspace_uid)
        except ValueError:
            removed_index = -1

        workspace_order = [
            uid for uid in workspace_order if uid != workspace.workspace_uid
        ]
        self.remove_workspace_runtime(workspace.workspace_uid)
        self.repository.delete_workspace(workspace.workspace_uid)

        next_active_uid: str | None = None
        if workspace_order:
            if removed_index < 0:
                removed_index = 0
            next_active_uid = workspace_order[
                min(removed_index, len(workspace_order) - 1)
            ]

        manifest["workspace_order"] = workspace_order
        manifest["active_workspace_uid"] = next_active_uid
        self.repository.save_manifest(manifest)
        return next_active_uid

    def set_active_workspace(self, workspace_uid: str | None) -> None:
        """Зберегти активний workspace у session.json."""
        manifest = self.repository.load_manifest()
        if workspace_uid is not None:
            workspace_uid = self.repository.load_workspace(workspace_uid).workspace_uid
        manifest["active_workspace_uid"] = workspace_uid
        self.repository.save_manifest(manifest)

    def set_layout_locked(self, locked: bool) -> None:
        """Змінити стан TWS-подібного замка середовища."""
        manifest = self.repository.load_manifest()
        manifest["layout_locked"] = bool(locked)
        self.repository.save_manifest(manifest)

    def is_layout_locked(self) -> bool:
        """Повернути стан замка середовища."""
        return bool(self.repository.load_manifest()["layout_locked"])

    @staticmethod
    def _require_unlocked(manifest: dict[str, Any]) -> None:
        if bool(manifest.get("layout_locked", False)):
            raise WorkspaceLayoutLockedError("Algorithm workspace layout is locked")

    @staticmethod
    def _make_unique_name(
        requested_name: str,
        workspaces: list[AlgorithmWorkspace],
    ) -> str:
        base_name = requested_name.strip()
        if not base_name:
            raise ValueError("display_name is required")

        existing_names = {workspace.display_name.casefold() for workspace in workspaces}
        if base_name.casefold() not in existing_names:
            return base_name

        suffix = 2
        while f"{base_name} ({suffix})".casefold() in existing_names:
            suffix += 1
        return f"{base_name} ({suffix})"
