from __future__ import annotations

import threading
from typing import Any, Dict, List, Tuple

from ortools.sat.python import cp_model

from .config import (
	MAX_DAY_WORKERS,
	MAX_NIGHT_WORKERS,
	MIN_DAY_WORKERS,
	MIN_NIGHT_WORKERS,
	SHIFT_DAY,
	SHIFT_LEAVE,
	SHIFT_NIGHT,
	SHIFT_OFF,
	SHIFT_OFF_NIGHT,
	TARGET_DAY_WORKERS,
	TARGET_NIGHT_WORKERS,
)
from .models import Worker


class SchedulerError(Exception):
	def __init__(self, message: str, diagnostics: dict[str, Any] | None = None):
		super().__init__(message)
		self.diagnostics = diagnostics


class SchedulerCancelledError(SchedulerError):
	pass


class _CancelSolutionCallback(cp_model.CpSolverSolutionCallback):
	def __init__(self, cancel_event: threading.Event):
		super().__init__()
		self._cancel_event = cancel_event

	def on_solution_callback(self) -> None:
		if self._cancel_event.is_set():
			self.StopSearch()


def _solve_model_with_cancel(solver: cp_model.CpSolver, model: cp_model.CpModel, cancel_event: threading.Event | None) -> int:
	if cancel_event is None:
		return solver.Solve(model)
	if cancel_event.is_set():
		raise SchedulerCancelledError("사용자가 요청을 취소했습니다.")
	cb, done = _CancelSolutionCallback(cancel_event), threading.Event()
	def watch() -> None:
		while not done.is_set():
			if cancel_event.wait(0.05):
				if hasattr(solver, "StopSearch"):
					solver.StopSearch()
				cb.StopSearch()
				break
	w = threading.Thread(target=watch, daemon=True)
	w.start()
	try:
		status = solver.Solve(model, cb)
	finally:
		done.set()
		w.join(timeout=0.5)
	if cancel_event.is_set():
		raise SchedulerCancelledError("사용자가 요청을 취소했습니다.")
	return status


class _SolveAttemptInfeasible(Exception):
	def __init__(self, status: int):
		super().__init__(status)
		self.status = status


DEFAULT_MAX_CONSECUTIVE_DAY = 5
DEFAULT_MAX_CONSECUTIVE_REST = 4
PENALTY_KEY_EMERGENCY = "emergency_range"
PENALTY_KEY_FIVE_REST = "five_rest_streak"
PENALTY_KEY_DAY_STREAK = "day_streak_over_default"
PENALTY_KEY_DOUBLE_NIGHT = "double_night_cycle"
DEFAULT_PENALTY_ORDER = (
	PENALTY_KEY_FIVE_REST,
	PENALTY_KEY_DAY_STREAK,
	PENALTY_KEY_EMERGENCY,
	PENALTY_KEY_DOUBLE_NIGHT,
)
RANKED_PENALTY_VALUES = (1_000_000_000, 100_000_000, 10_000_000, 1_000_000)
FIVE_REST_STREAK_PENALTY = 1_000_000_000
DAY_STREAK_OVER_DEFAULT_PENALTY = 100_000_000
EMERGENCY_DAY_PENALTY = 10_000_000
DOUBLE_NIGHT_CYCLE_PENALTY = 1_000_000
FIXED_REST_EXTENSION_PENALTY = 500_000
REPAIR_CHANGE_PENALTY = 100_000
TO_TARGET_DEVIATION_PENALTY = 5_000
FOUR_REST_STREAK_PENALTY = 2_500
THREE_REST_STREAK_PENALTY = 250
DAY_WORKLOAD_GAP_PENALTY = 30
PREFERENCE_MISMATCH_PENALTY = 2
DAY_ONLY_ONE_DAY_THEN_REST_PENALTY = 35
DAY_ONLY_TWO_DAY_THEN_REST_PENALTY = 2
DAY_ONLY_FOUR_DAY_SINGLE_REST_PENALTY = 4
GENERAL_ONE_DAY_THEN_REST_PENALTY = 5
GENERAL_THREE_DAY_THEN_NIGHT_PENALTY = 3
GENERAL_FOUR_DAY_THEN_NIGHT_PENALTY = 100
GENERAL_FOUR_DAY_THEN_DAY_PENALTY = 4
MAX_DAY_SINGLE_REST_PENALTY = 70
MAX_DAY_POST_REST_EXTRA_DAY_PENALTY = 50
SOLVER_MAX_TIME_SECONDS = 40.0


def _cp_status_name(status: int) -> str:
	return {
		cp_model.OPTIMAL: "OPTIMAL",
		cp_model.FEASIBLE: "FEASIBLE",
		cp_model.INFEASIBLE: "INFEASIBLE",
		cp_model.MODEL_INVALID: "MODEL_INVALID",
		cp_model.UNKNOWN: "UNKNOWN",
	}.get(status, str(status))


def _normalize_penalty_order(order: Any) -> list[str]:
	seen: set[str] = set()
	normalized: list[str] = []
	valid = set(DEFAULT_PENALTY_ORDER)
	for key in order or []:
		token = str(key or "").strip()
		if token in valid and token not in seen:
			normalized.append(token)
			seen.add(token)
	for key in DEFAULT_PENALTY_ORDER:
		if key not in seen:
			normalized.append(key)
	return normalized


def _penalty_values_from_cfg(cfg: dict) -> dict[str, int]:
	order = _normalize_penalty_order(cfg.get("penalty_order"))
	return {
		key: RANKED_PENALTY_VALUES[index]
		for index, key in enumerate(order)
	}


def _is_worker_active_on_day(worker: Worker, day: int) -> bool:
	if worker.start_day is not None and day < worker.start_day:
		return False
	if worker.end_day is not None and day > worker.end_day:
		return False
	return True


def _worker_dedicated_shift(worker: Worker) -> str:
	value = str(getattr(worker, "dedicated_shift", "") or "").strip().lower()
	if not value and getattr(worker, "is_only_day", False):
		value = "day"
	return value if value in ("day", "night") else ""


REST_STREAK_SHIFTS = {SHIFT_OFF, SHIFT_LEAVE}
SHIFT_LABELS = {
	SHIFT_DAY: "주간",
	SHIFT_NIGHT: "야간",
	SHIFT_OFF_NIGHT: "비번",
	SHIFT_OFF: "휴무",
	SHIFT_LEAVE: "연가",
}


def _shift_label(value: int | str | None) -> str:
	if value is None:
		return "미지정"
	return SHIFT_LABELS.get(value, str(value))


def _is_rest_streak_shift(value: int | str | None) -> bool:
	return value in REST_STREAK_SHIFTS


def _fixed_rest_runs(forced: Dict[int, int | str], num_days: int) -> List[Tuple[int, int]]:
	runs: List[Tuple[int, int]] = []
	start: int | None = None

	for day in range(num_days):
		if _is_rest_streak_shift(forced.get(day)):
			if start is None:
				start = day
			continue

		if start is not None:
			runs.append((start, day - 1))
			start = None

	if start is not None:
		runs.append((start, num_days - 1))

	return runs


def _rest_day_indicator(
	model: cp_model.CpModel,
	x: dict,
	w_idx: int,
	day: int,
) -> cp_model.IntVar:
	is_rest = model.NewBoolVar(f"rest_w{w_idx}_d{day}")
	rest_sum = x[w_idx, day, SHIFT_OFF] + x[w_idx, day, SHIFT_LEAVE]
	model.Add(rest_sum == 1).OnlyEnforceIf(is_rest)
	model.Add(rest_sum == 0).OnlyEnforceIf(is_rest.Not())
	return is_rest


def _rest_window_indicator(
	model: cp_model.CpModel,
	x: dict,
	w_idx: int,
	start: int,
	length: int,
) -> cp_model.IntVar:
	window = range(start, start + length)
	all_rest = model.NewBoolVar(f"rest_streak_w{w_idx}_d{start}_len{length}")
	rest_days = [
		_rest_day_indicator(model, x, w_idx, day)
		for day in window
	]
	for rest_day in rest_days:
		model.AddImplication(all_rest, rest_day)
	model.AddBoolOr([rest_day.Not() for rest_day in rest_days] + [all_rest])
	return all_rest


def _add_rest_streak_policy(
	model: cp_model.CpModel,
	x: dict,
	workers: List[Worker],
	forced_by_worker: List[Dict[int, int | str]],
	num_days: int,
	objective_terms: list,
	allow_auto_five_off_streaks: bool,
	max_consecutive_rest: int,
	five_rest_penalty: int,
) -> None:
	limit_window_length = max(1, int(max_consecutive_rest)) + 1
	penalty_by_length: dict[int, int] = {}
	if limit_window_length > 3:
		penalty_by_length[3] = THREE_REST_STREAK_PENALTY
	if limit_window_length > 4:
		penalty_by_length[4] = FOUR_REST_STREAK_PENALTY
	penalty_by_length[limit_window_length] = five_rest_penalty
	policy_lengths = sorted(penalty_by_length)

	for w_idx, worker in enumerate(workers):
		forced = forced_by_worker[w_idx]
		adj_days: set[int] = set()
		for run_start, run_end in _fixed_rest_runs(forced, num_days):
			if run_end - run_start + 1 < 2:
				continue
			for adj in (run_start - 1, run_end + 1):
				if 0 <= adj < num_days and _is_worker_active_on_day(worker, adj) and not _is_rest_streak_shift(forced.get(adj)):
					adj_days.add(adj)
		for adj in sorted(adj_days):
			objective_terms.append(x[w_idx, adj, SHIFT_OFF] * FIXED_REST_EXTENSION_PENALTY)

		for length in policy_lengths:
			if num_days < length:
				continue
			for start in range(0, num_days - length + 1):
				window = range(start, start + length)
				if any(not _is_worker_active_on_day(worker, day) for day in window):
					continue
				if all(_is_rest_streak_shift(forced.get(day)) for day in window):
					continue

				all_rest = _rest_window_indicator(model, x, w_idx, start, length)
				if length == limit_window_length and not allow_auto_five_off_streaks:
					model.Add(all_rest == 0)
				else:
					penalty = penalty_by_length.get(length)
					if penalty:
						objective_terms.append(all_rest * penalty)


def _day_window_indicator(
	model: cp_model.CpModel,
	x: dict,
	w_idx: int,
	start: int,
	length: int,
) -> cp_model.IntVar:
	all_day = model.NewBoolVar(f"day_streak_w{w_idx}_d{start}_len{length}")
	day_vars = [x[w_idx, day, SHIFT_DAY] for day in range(start, start + length)]
	model.AddBoolAnd(day_vars).OnlyEnforceIf(all_day)
	model.AddBoolOr([day_var.Not() for day_var in day_vars] + [all_day])
	return all_day


def _and_indicator(
	model: cp_model.CpModel,
	name: str,
	literals: list,
) -> cp_model.IntVar:
	indicator = model.NewBoolVar(name)
	model.AddBoolAnd(literals).OnlyEnforceIf(indicator)
	model.AddBoolOr([literal.Not() for literal in literals] + [indicator])
	return indicator


def _active_on_all_days(worker: Worker, days: range) -> bool:
	return all(_is_worker_active_on_day(worker, day) for day in days)


def _uses_day_only_shape_rules(worker: Worker, max_night_workers: int) -> bool:
	return max_night_workers <= 0 or _worker_dedicated_shift(worker) == "day"


def _add_day_streak_policy(
	model: cp_model.CpModel,
	x: dict,
	workers: List[Worker],
	forced_by_worker: List[Dict[int, int | str]],
	num_days: int,
	objective_terms: list,
	max_consecutive_day: int,
	day_streak_penalty: int,
	allow_user_forced_rule_violations: bool,
) -> None:
	max_allowed = max(1, int(max_consecutive_day))
	if max_allowed < num_days:
		for w_idx in range(len(workers)):
			forced = forced_by_worker[w_idx]
			for start in range(0, num_days - max_allowed):
				window = range(start, start + max_allowed + 1)
				if (
					allow_user_forced_rule_violations
					and all(forced.get(day) == SHIFT_DAY for day in window)
				):
					continue
				model.Add(
					sum(x[w_idx, day, SHIFT_DAY] for day in window) <= max_allowed
				)

		for w_idx in range(len(workers)):
			forced = forced_by_worker[w_idx]
			for start in range(0, num_days - max_allowed):
				window = range(start, start + max_allowed)
				next_day = start + max_allowed
				if allow_user_forced_rule_violations and all(forced.get(day) == SHIFT_DAY for day in window) and forced.get(next_day) == SHIFT_NIGHT:
					continue
				model.AddBoolOr([x[w_idx, day, SHIFT_DAY].Not() for day in window] + [x[w_idx, next_day, SHIFT_NIGHT].Not()])

	if max_allowed <= DEFAULT_MAX_CONSECUTIVE_DAY or num_days <= DEFAULT_MAX_CONSECUTIVE_DAY:
		return

	soft_window_length = DEFAULT_MAX_CONSECUTIVE_DAY + 1
	for w_idx, worker in enumerate(workers):
		for start in range(0, num_days - soft_window_length + 1):
			window = range(start, start + soft_window_length)
			if any(not _is_worker_active_on_day(worker, day) for day in window):
				continue
			all_day = _day_window_indicator(model, x, w_idx, start, soft_window_length)
			objective_terms.append(all_day * day_streak_penalty)


def _add_day_rest_shape_policy(
	model: cp_model.CpModel,
	x: dict,
	workers: List[Worker],
	num_days: int,
	objective_terms: list,
	max_consecutive_day: int,
	active_max_night_workers: int,
) -> None:
	max_allowed = max(1, int(max_consecutive_day))

	for w_idx, worker in enumerate(workers):
		day_only_rules = _uses_day_only_shape_rules(worker, active_max_night_workers)

		for start in range(1, num_days - 1):
			window = range(start - 1, start + 2)
			if not _active_on_all_days(worker, window):
				continue
			rest_next = _rest_day_indicator(model, x, w_idx, start + 1)
			one_day_then_rest = _and_indicator(
				model,
				f"one_day_then_rest_w{w_idx}_d{start}",
				[
					x[w_idx, start - 1, SHIFT_DAY].Not(),
					x[w_idx, start, SHIFT_DAY],
					rest_next,
				],
			)
			objective_terms.append(
				one_day_then_rest
				* (
					DAY_ONLY_ONE_DAY_THEN_REST_PENALTY
					if day_only_rules
					else GENERAL_ONE_DAY_THEN_REST_PENALTY
				)
			)

		if day_only_rules:
			for start in range(1, num_days - 2):
				window = range(start - 1, start + 3)
				if not _active_on_all_days(worker, window):
					continue
				rest_next = _rest_day_indicator(model, x, w_idx, start + 2)
				two_day_then_rest = _and_indicator(
					model,
					f"two_day_then_rest_w{w_idx}_d{start}",
					[
						x[w_idx, start - 1, SHIFT_DAY].Not(),
						x[w_idx, start, SHIFT_DAY],
						x[w_idx, start + 1, SHIFT_DAY],
						rest_next,
					],
				)
				objective_terms.append(two_day_then_rest * DAY_ONLY_TWO_DAY_THEN_REST_PENALTY)

			for start in range(1, num_days - 5):
				window = range(start - 1, start + 6)
				if not _active_on_all_days(worker, window):
					continue
				rest_after_run = _rest_day_indicator(model, x, w_idx, start + 4)
				rest_after_single_rest = _rest_day_indicator(model, x, w_idx, start + 5)
				four_day_single_rest = _and_indicator(
					model,
					f"day_only_four_day_single_rest_w{w_idx}_d{start}",
					[
						x[w_idx, start - 1, SHIFT_DAY].Not(),
						x[w_idx, start, SHIFT_DAY],
						x[w_idx, start + 1, SHIFT_DAY],
						x[w_idx, start + 2, SHIFT_DAY],
						x[w_idx, start + 3, SHIFT_DAY],
						rest_after_run,
						rest_after_single_rest.Not(),
					],
				)
				objective_terms.append(
					four_day_single_rest * DAY_ONLY_FOUR_DAY_SINGLE_REST_PENALTY
				)
		else:
			for start in range(0, num_days - 3):
				window = range(start, start + 4)
				if not _active_on_all_days(worker, window):
					continue
				literals = [
					x[w_idx, start, SHIFT_DAY],
					x[w_idx, start + 1, SHIFT_DAY],
					x[w_idx, start + 2, SHIFT_DAY],
					x[w_idx, start + 3, SHIFT_NIGHT],
				]
				if start > 0 and _is_worker_active_on_day(worker, start - 1):
					literals.insert(0, x[w_idx, start - 1, SHIFT_DAY].Not())
				three_day_then_night = _and_indicator(
					model,
					f"general_three_day_then_night_w{w_idx}_d{start}",
					literals,
				)
				objective_terms.append(
					three_day_then_night * GENERAL_THREE_DAY_THEN_NIGHT_PENALTY
				)

			for start in range(0, num_days - 4):
				window = range(start, start + 5)
				if not _active_on_all_days(worker, window):
					continue
				four_day_then_night = _and_indicator(
					model,
					f"general_four_day_then_night_w{w_idx}_d{start}",
					[
						x[w_idx, start, SHIFT_DAY],
						x[w_idx, start + 1, SHIFT_DAY],
						x[w_idx, start + 2, SHIFT_DAY],
						x[w_idx, start + 3, SHIFT_DAY],
						x[w_idx, start + 4, SHIFT_NIGHT],
					],
				)
				objective_terms.append(four_day_then_night * GENERAL_FOUR_DAY_THEN_NIGHT_PENALTY)

				four_day_then_day = _and_indicator(
					model,
					f"general_four_day_then_day_w{w_idx}_d{start}",
					[
						x[w_idx, start, SHIFT_DAY],
						x[w_idx, start + 1, SHIFT_DAY],
						x[w_idx, start + 2, SHIFT_DAY],
						x[w_idx, start + 3, SHIFT_DAY],
						x[w_idx, start + 4, SHIFT_DAY],
					],
				)
				objective_terms.append(four_day_then_day * GENERAL_FOUR_DAY_THEN_DAY_PENALTY)

		if max_allowed + 1 >= num_days:
			continue

		for start in range(0, num_days - max_allowed - 1):
			base_days = range(start, start + max_allowed)
			rest_day = start + max_allowed
			next_day = rest_day + 1
			if not _active_on_all_days(worker, range(start, next_day + 1)):
				continue
			rest_after_max = _rest_day_indicator(model, x, w_idx, rest_day)
			second_rest = _rest_day_indicator(model, x, w_idx, next_day)
			single_rest_after_max = _and_indicator(
				model,
				f"max_day_single_rest_w{w_idx}_d{start}",
				[
					*[x[w_idx, day, SHIFT_DAY] for day in base_days],
					rest_after_max,
					second_rest.Not(),
				],
			)
			objective_terms.append(single_rest_after_max * MAX_DAY_SINGLE_REST_PENALTY)

			for extra_day in range(next_day + 1, num_days):
				if not _active_on_all_days(worker, range(start, extra_day + 1)):
					continue
				extra_day_after_short_rest = _and_indicator(
					model,
					f"max_day_post_rest_extra_day_w{w_idx}_d{start}_extra{extra_day}",
					[
						*[x[w_idx, day, SHIFT_DAY] for day in base_days],
						rest_after_max,
						*[x[w_idx, day, SHIFT_DAY] for day in range(next_day, extra_day + 1)],
					],
				)
				objective_terms.append(
					extra_day_after_short_rest * MAX_DAY_POST_REST_EXTRA_DAY_PENALTY
				)


def _find_night_after_max_day_streak(
	schedule: List[List[int | str]],
	workers: List[Worker],
	max_consecutive_day: int,
	forced_by_worker: List[Dict[int, int | str]] | None = None,
	allow_user_forced_rule_violations: bool = False,
) -> tuple[int, int] | None:
	max_allowed = max(1, int(max_consecutive_day))
	for w_idx, row in enumerate(schedule):
		if len(row) <= max_allowed:
			continue
		forced = forced_by_worker[w_idx] if forced_by_worker is not None else {}
		for start in range(0, len(row) - max_allowed):
			next_day = start + max_allowed
			if not _active_on_all_days(workers[w_idx], range(start, next_day + 1)):
				continue
			if allow_user_forced_rule_violations and all(forced.get(day) == SHIFT_DAY for day in range(start, next_day)) and forced.get(next_day) == SHIFT_NIGHT:
				continue
			if all(row[day] == SHIFT_DAY for day in range(start, next_day)) and row[next_day] == SHIFT_NIGHT:
				return w_idx, start
	return None


def _build_to_config(to_cfg: dict | None) -> dict:
	cfg = to_cfg or {}
	allow_min_d = int(cfg.get("allow_min_d", MIN_DAY_WORKERS))
	allow_max_d = int(cfg.get("allow_max_d", MAX_DAY_WORKERS))
	allow_min_n = int(cfg.get("allow_min_n", MIN_NIGHT_WORKERS))
	allow_max_n = int(cfg.get("allow_max_n", MAX_NIGHT_WORKERS))
	return {
		"tgt_d": int(cfg.get("tgt_d", TARGET_DAY_WORKERS)),
		"tgt_n": int(cfg.get("tgt_n", TARGET_NIGHT_WORKERS)),
		"allow_min_d": allow_min_d,
		"allow_max_d": allow_max_d,
		"allow_min_n": allow_min_n,
		"allow_max_n": allow_max_n,
		"use_emergency_range": bool(cfg.get("use_emergency_range", False)),
		"em_min_d": int(cfg.get("em_min_d", allow_min_d)),
		"em_max_d": int(cfg.get("em_max_d", allow_max_d)),
		"em_min_n": int(cfg.get("em_min_n", allow_min_n)),
		"em_max_n": int(cfg.get("em_max_n", allow_max_n)),
		"special_shifts": dict(cfg.get("special_shifts", {})),
		"use_preference": bool(cfg.get("use_preference", False)),
		"allow_leave_after_off_night": bool(cfg.get("allow_leave_after_off_night", False)),
		"allow_double_night_cycle": bool(cfg.get("allow_double_night_cycle", False)),
		"max_consecutive_day": max(1, int(cfg.get("max_consecutive_day", DEFAULT_MAX_CONSECUTIVE_DAY))),
		"max_consecutive_rest": max(1, int(cfg.get("max_consecutive_rest", DEFAULT_MAX_CONSECUTIVE_REST))),
		"allow_user_forced_rule_violations": bool(cfg.get("allow_user_forced_rule_violations", False)),
		"penalty_order": _normalize_penalty_order(cfg.get("penalty_order")),
	}


def _validate_day(day: int, num_days: int, worker_name: str, field_name: str) -> None:
	if day < 0 or day >= num_days:
		raise SchedulerError(
			f"{worker_name}: {field_name}에 범위를 벗어난 날짜 인덱스가 있습니다 ({day + 1}일)."
		)


def _collect_forced_assignments(worker: Worker, num_days: int) -> Dict[int, int | str]:
	forced: Dict[int, int | str] = {}

	def set_forced(day: int, value: int | str, field_name: str) -> None:
		_validate_day(day, num_days, worker.name, field_name)
		if day in forced and forced[day] != value:
			raise SchedulerError(
				f"{worker.name}: {day + 1}일에 서로 다른 고정 근무가 중복 지정되었습니다."
			)
		forced[day] = value

	for d in worker.fixed_day_days:
		set_forced(int(d), SHIFT_DAY, "fixed_day_days")
	for d in worker.fixed_night_days:
		set_forced(int(d), SHIFT_NIGHT, "fixed_night_days")
	for d in worker.fixed_off_night_days:
		set_forced(int(d), SHIFT_OFF_NIGHT, "fixed_off_night_days")
	for d in worker.fixed_off_days:
		set_forced(int(d), SHIFT_OFF, "fixed_off_days")
	for d in worker.fixed_leave_days:
		set_forced(int(d), SHIFT_LEAVE, "fixed_leave_days")

	for abbr, days in worker.custom_shifts.items():
		for d in days:
			set_forced(int(d), str(abbr), f"custom_shifts[{abbr}]")

	return forced


def _is_user_forced_shift(forced: Dict[int, int | str], day: int, shift: int | None = None) -> bool:
	value = forced.get(day)
	if shift is None:
		return value is not None
	return value == shift


def _is_forced_double_night_start(forced: Dict[int, int | str], day: int) -> bool:
	return forced.get(day) == SHIFT_NIGHT and forced.get(day + 1) == SHIFT_NIGHT


def _is_forced_double_night_second(forced: Dict[int, int | str], day: int) -> bool:
	return day > 0 and forced.get(day - 1) == SHIFT_NIGHT and forced.get(day) == SHIFT_NIGHT


def _previous_night_requires_off_night(
	forced: Dict[int, int | str],
	day: int,
	allow_user_forced_rule_violations: bool,
) -> bool:
	if day <= 0 or forced.get(day - 1) != SHIFT_NIGHT:
		return False
	if allow_user_forced_rule_violations and _is_forced_double_night_second(forced, day - 1):
		return False
	return True


def _validate_user_forced_override_patterns(
	worker: Worker,
	forced: Dict[int, int | str],
	num_days: int,
) -> None:
	label = worker.name or "이름 없는 근무자"
	for day in range(num_days - 2):
		if (
			forced.get(day) == SHIFT_NIGHT
			and forced.get(day + 1) == SHIFT_NIGHT
			and forced.get(day + 2) == SHIFT_NIGHT
		):
			raise SchedulerError(f"{label}: 야간은 사용자 강제 지정이어도 최대 2일까지만 연속 지정할 수 있습니다.")

	for day in range(num_days - 1):
		if not _is_forced_double_night_start(forced, day):
			continue
		rest_day = day + 2
		if rest_day >= num_days:
			raise SchedulerError(f"{label}: 야간 2연속 뒤에는 휴무가 필요합니다.")
		if forced.get(rest_day) is not None and forced.get(rest_day) != SHIFT_OFF:
			raise SchedulerError(f"{label}: 야간 2연속 뒤에는 휴무가 지정되어야 합니다.")


def diagnose_infeasibility(workers: List[Worker], num_days: int, cfg: dict) -> str | None:
    """스케줄 생성이 불가능한 원인을 분석하여 설명 메시지를 반환한다."""
    min_d, min_n = _diagnostic_min_staffing(cfg)
    basis_label = "예외 범위" if bool(cfg.get("use_emergency_range", False)) else "기본 범위"
    allow_user_forced_rule_violations = bool(cfg.get("allow_user_forced_rule_violations", False))
    reasons = []

    # 1. 일자별 최소 인원 충족 여부 (가장 흔한 원인)
    for d in range(num_days):
        stats = _daily_capacity_stats(workers, num_days, d, allow_user_forced_rule_violations)
        fixed_day = stats["fixed_day"]
        fixed_night = stats["fixed_night"]
        fixed_off_night = stats["fixed_off_night"]
        required_off_night = _required_off_night_for_day(workers, num_days, d, min_n)
        day_need = max(0, min_d - fixed_day)
        night_need = max(0, min_n - fixed_night)
        off_night_need = max(0, required_off_night - fixed_off_night)
        day_only = stats["day_only"]
        night_only = stats["night_only"]
        both = stats["both"]
        day_possible = fixed_day + day_only + both
        night_possible = fixed_night + night_only + both
        off_night_possible = fixed_off_night + night_only + both
        combined_possible = fixed_day + fixed_night + fixed_off_night + day_only + night_only + both
        combined_needed = min_d + min_n + required_off_night
        day_reasons = []

        if day_possible < min_d:
            day_reasons.append(f"주간 최소 {min_d}명 중 최대 {day_possible}명만 가능")
        if night_possible < min_n:
            day_reasons.append(f"야간 최소 {min_n}명 중 최대 {night_possible}명만 가능")
        if off_night_possible < required_off_night:
            day_reasons.append(f"전날 야간에 따른 비번 최소 {required_off_night}명 중 최대 {off_night_possible}명만 가능")
        if night_need + off_night_need > night_only + both:
            day_reasons.append(
                f"야간/비번 필요 {night_need + off_night_need}명 중 최대 {night_only + both}명만 가능"
            )
        if day_need + night_need + off_night_need > day_only + night_only + both:
            day_reasons.append(
                f"남은 주/야/비 필요 {day_need + night_need + off_night_need}명 중 최대 {day_only + night_only + both}명만 가능"
            )
        if combined_possible < combined_needed:
            day_reasons.append(f"주간+야간+비번 최소 {combined_needed}명 중 최대 {combined_possible}명만 가능")

        if day_reasons and not _daily_to_violation_is_user_forced(
            workers,
            [_collect_forced_assignments(worker, num_days) for worker in workers],
            num_days,
            d,
            min_d,
            max(len(workers), min_d),
            min_n,
            max(len(workers), min_n),
            allow_user_forced_rule_violations,
        ):
            reasons.append(
                f"● {d+1}일: {basis_label} 기준으로 {', '.join(day_reasons)}합니다. "
                f"{_unavailable_summary(stats['unavailable'])} "
                "휴무/연가/비번/기타 근무 입력이나 기본 TO 설정을 조정해 주세요."
            )

    # 2. 고정 근무 간의 규칙 위반 (사용자 입력 오류)
    for w in workers:
        forced = _collect_forced_assignments(w, num_days)
        allow_leave_after_off_night = bool(cfg.get("allow_leave_after_off_night", False))
        allow_double_night_cycle = bool(cfg.get("allow_double_night_cycle", False))
        worker_label = w.name or "이름 없는 근무자"

        # 야-비-휴 규칙과 고정 근무 충돌 체크
        for d in range(num_days - 1):
            current = forced.get(d)
            next_shift = forced.get(d + 1)
            if current == SHIFT_NIGHT and next_shift is not None and next_shift != SHIFT_OFF_NIGHT:
                if allow_user_forced_rule_violations and _is_forced_double_night_start(forced, d):
                    continue
                reasons.append(
                    f"● {worker_label}: {d+1}일 야간 다음 {d+2}일은 비번이어야 하는데 "
                    f"{_shift_label(next_shift)}이 지정되었습니다."
                )

            if current == SHIFT_OFF_NIGHT and next_shift is not None:
                if allow_user_forced_rule_violations and forced.get(d + 1) is not None:
                    continue
                allowed_next = {SHIFT_OFF}
                if allow_leave_after_off_night:
                    allowed_next.add(SHIFT_LEAVE)
                can_double_cycle = allow_double_night_cycle and d >= 1 and d + 4 < num_days
                if can_double_cycle:
                    allowed_next.add(SHIFT_NIGHT)
                if next_shift not in allowed_next:
                    allowed_text = "휴무"
                    if allow_leave_after_off_night:
                        allowed_text += " 또는 연가"
                    if can_double_cycle:
                        allowed_text += " 또는 야간"
                    reasons.append(
                        f"● {worker_label}: {d+1}일 비번 다음 {d+2}일은 {allowed_text}이어야 하는데 "
                        f"{_shift_label(next_shift)}이 지정되었습니다."
                    )

        for d in range(1, num_days):
            current = forced.get(d)
            prev_shift = forced.get(d - 1)
            if current == SHIFT_OFF_NIGHT and prev_shift is not None and prev_shift != SHIFT_NIGHT:
                reasons.append(
                    f"● {worker_label}: {d+1}일 비번은 전날 {d}일이 야간이어야 하는데 "
                    f"{_shift_label(prev_shift)}이 지정되었습니다."
                )
        
        # 전담 근무자 고정 근무 충돌 체크
        dedicated_shift = _worker_dedicated_shift(w)
        if dedicated_shift == "day" and not allow_user_forced_rule_violations:
            for d, val in forced.items():
                if val == SHIFT_NIGHT:
                    reasons.append(f"● {worker_label}: 주간 전담인데 {d+1}일에 야간 근무가 지정되었습니다.")
                elif val == SHIFT_OFF_NIGHT and d >= 1 and _is_worker_active_on_day(w, d - 1) and forced.get(d - 1) != SHIFT_NIGHT:
                    reasons.append(f"● {worker_label}: 주간 전담은 전날({d}일) 야간이 없어 {d+1}일에 비번을 지정할 수 없습니다.")
        elif dedicated_shift == "night" and not allow_user_forced_rule_violations:
            for d, val in forced.items():
                if val == SHIFT_DAY:
                    reasons.append(f"● {worker_label}: 야간 전담인데 {d+1}일에 주간 근무가 지정되었습니다.")

        # 근무 기간 외 근무 지정 체크
        if w.start_day is not None:
            for d in range(w.start_day):
                if forced.get(d) in [SHIFT_DAY, SHIFT_NIGHT]:
                    reasons.append(f"● {worker_label}: 근무 시작일({w.start_day+1}일) 이전인 {d+1}일에 근무가 지정되었습니다.")
        if w.end_day is not None:
            for d in range(w.end_day + 1, num_days):
                if forced.get(d) in [SHIFT_DAY, SHIFT_NIGHT]:
                    reasons.append(f"● {worker_label}: 근무 종료일({w.end_day+1}일) 이후인 {d+1}일에 근무가 지정되었습니다.")

    return "\n".join(reasons) if reasons else None


def _diagnostic_min_staffing(cfg: dict) -> tuple[int, int]:
    if bool(cfg.get("use_emergency_range", False)):
        return int(cfg.get("em_min_d", cfg["allow_min_d"])), int(cfg.get("em_min_n", cfg["allow_min_n"]))
    return int(cfg["allow_min_d"]), int(cfg["allow_min_n"])


def _daily_capacity_stats(
	workers: List[Worker],
	num_days: int,
	day: int,
	allow_user_forced_rule_violations: bool = False,
	forced_by_worker: List[Dict[int, int | str]] | None = None,
) -> dict[str, object]:
    stats = {
        "fixed_day": 0,
        "fixed_night": 0,
        "fixed_off_night": 0,
        "day_only": 0,
        "night_only": 0,
        "both": 0,
        "unavailable": [],
    }

    for index, worker in enumerate(workers):
        label = worker.name or f"근무자{index + 1}"
        forced = forced_by_worker[index] if forced_by_worker is not None else _collect_forced_assignments(worker, num_days)
        current = forced.get(day)
        previous = forced.get(day - 1) if day > 0 else None

        if not _is_worker_active_on_day(worker, day):
            stats["unavailable"].append(f"{label}(기간 외)")
            continue

        forced_off_night = (day == 0 and worker.prev_month_last_day_night) or _previous_night_requires_off_night(
            forced,
            day,
            allow_user_forced_rule_violations,
        )
        forced_off_after_off_night = (
            day == 1 and worker.prev_month_last_day_night
        ) or previous == SHIFT_OFF_NIGHT

        if current == SHIFT_DAY:
            stats["fixed_day"] += 1
            continue
        if current == SHIFT_NIGHT:
            stats["fixed_night"] += 1
            continue
        if current == SHIFT_OFF_NIGHT or forced_off_night:
            stats["fixed_off_night"] += 1
            stats["unavailable"].append(f"{label}(비번)")
            continue
        if current == SHIFT_OFF or forced_off_after_off_night:
            stats["unavailable"].append(f"{label}(휴무)")
            continue
        if current == SHIFT_LEAVE:
            stats["unavailable"].append(f"{label}(연가)")
            continue
        if isinstance(current, str):
            stats["unavailable"].append(f"{label}(기타 근무)")
            continue

        dedicated_shift = _worker_dedicated_shift(worker)
        if dedicated_shift == "day":
            stats["day_only"] += 1
        elif dedicated_shift == "night":
            stats["night_only"] += 1
        else:
            stats["both"] += 1

    return stats


def _daily_to_violation_is_user_forced(
	workers: List[Worker],
	forced_by_worker: List[Dict[int, int | str]],
	num_days: int,
	day: int,
	min_day: int,
	max_day: int,
	min_night: int,
	max_night: int,
	allow_user_forced_rule_violations: bool,
) -> bool:
	if not allow_user_forced_rule_violations:
		return False
	if not any(forced.get(day) is not None for forced in forced_by_worker):
		return False

	stats = _daily_capacity_stats(
		workers,
		num_days,
		day,
		allow_user_forced_rule_violations,
		forced_by_worker,
	)
	fixed_day = int(stats["fixed_day"])
	fixed_night = int(stats["fixed_night"])
	day_possible = fixed_day + int(stats["day_only"]) + int(stats["both"])
	night_possible = fixed_night + int(stats["night_only"]) + int(stats["both"])
	return (
		fixed_day > max_day
		or fixed_night > max_night
		or day_possible < min_day
		or night_possible < min_night
	)


def _required_off_night_for_day(workers: List[Worker], num_days: int, day: int, min_night: int) -> int:
    if day <= 0:
        return sum(1 for worker in workers if worker.prev_month_last_day_night)

    previous_day = day - 1
    fixed_previous_night = 0
    for worker in workers:
        if not _is_worker_active_on_day(worker, previous_day):
            continue
        forced = _collect_forced_assignments(worker, num_days)
        if forced.get(previous_day) == SHIFT_NIGHT:
            fixed_previous_night += 1
    return max(0, min_night, fixed_previous_night)


def _unavailable_summary(unavailable: list[str]) -> str:
    if not unavailable:
        return "배치 제외 인원은 없습니다."
    shown = ", ".join(unavailable[:5])
    suffix = f" 외 {len(unavailable) - 5}명" if len(unavailable) > 5 else ""
    return f"배치 제외 인원: {shown}{suffix}."


def _compress_days_korean(days: list[int]) -> str:
	uniq = sorted(set(days))
	if not uniq:
		return ""
	out, s, p = [], uniq[0], uniq[0]
	for d in uniq[1:]:
		if d == p + 1:
			p = d
		else:
			out.append(f"{s}일" if s == p else f"{s}~{p}일")
			s = p = d
	out.append(f"{s}일" if s == p else f"{s}~{p}일")
	return ", ".join(out)


def _format_unsat_core_diagnostics(core_items: list[dict[str, Any]], scope_label: str) -> dict[str, Any]:
	shift_short = {SHIFT_DAY: "주", SHIFT_NIGHT: "야", SHIFT_OFF_NIGHT: "비", SHIFT_OFF: "휴", SHIFT_LEAVE: "연"}
	h_cells, h_workers, h_days, lines = [], [], [], []
	per_worker: dict[int, dict[str, Any]] = {}
	d_rules: dict[int, list[str]] = {}
	to_lbl = {"to_min_day": "주간 최소", "to_max_day": "주간 최대", "to_min_night": "야간 최소", "to_max_night": "야간 최대"}

	def ensure_w(wi: int, wn: str) -> dict[str, Any]:
		return per_worker.setdefault(wi, {"name": wn, "fixed": [], "rules": []})

	for it in core_items:
		t = it["type"]
		if t == "fixed_shift":
			wi, wn, day, rep = int(it["worker_index"]), str(it["worker_name"]), int(it["day"]), bool(it.get("is_repair_edit"))
			s_short = shift_short.get(it["shift"], str(it["shift"]))
			ensure_w(wi, wn)["fixed"].append((day, s_short, rep))
			h_cells.append({"worker_index": wi, "day": day, "reason": f"{wn} {day}일 " + ("부분 편집" if rep else "고정") + f" {s_short}"})
		elif t == "target_hours":
			wi, wn, hrs = int(it["worker_index"]), str(it["worker_name"]), int(it["target_hours"])
			ensure_w(wi, wn)["rules"].append(f"목표시간 {hrs}시간")
			h_workers.append({"worker_index": wi, "field": "target_hours", "reason": f"목표시간 {hrs}시간"})
		elif t == "dedicated_shift":
			wi, wn, ded = int(it["worker_index"]), str(it["worker_name"]), str(it["dedicated"])
			ensure_w(wi, wn)["rules"].append(f"{ded} 설정")
			h_workers.append({"worker_index": wi, "field": "dedicated_shift", "reason": f"{ded} 설정"})
		elif t in ("day_streak", "night_cycle", "prev_month_night"):
			wi, wn = int(it["worker_index"]), str(it["worker_name"])
			msg = "주간 최대 " + str(it["limit"]) + "일 연속 제한" if t == "day_streak" else ("야-비-휴 교대 규칙" if t == "night_cycle" else "전월 말일 야간 설정")
			ensure_w(wi, wn)["rules"].append(msg)
			h_workers.append({"worker_index": wi, "field": "name", "reason": msg})
		elif t in to_lbl:
			d_rules.setdefault(int(it["day"]), []).append(f"{to_lbl[t]} " + str(int(it["value"])) + "명")

	to_days = sorted(d_rules.keys())
	for day in to_days:
		h_days.append({"day": day, "reason": ", ".join(d_rules[day])})

	if len(to_days) == 1:
		d0 = to_days[0]
		summary = f"{d0}일 인원 조건(TO) 충돌: " + ", ".join(d_rules[d0])
	elif len(to_days) > 1:
		summary = f"{_compress_days_korean(to_days)} 인원 조건(TO) 충돌"
		for day in to_days:
			lines.append(f"● {day}일 인원 조건(TO): " + ", ".join(d_rules[day]))
	elif len(per_worker) == 1:
		only_name = str(next(iter(per_worker.values()))["name"])
		summary = f"{only_name}의 근무 조건이 서로 충돌합니다."
	else:
		summary = f"아래 조건({scope_label})이 서로 충돌하여 근무표를 생성할 수 없습니다."

	simple_by_day: dict[int, list[str]] = {}
	complex_workers: list[tuple[int, dict[str, Any]]] = []
	for wi, info in sorted(per_worker.items()):
		w_name = str(info["name"])
		if not info["rules"] and len(info["fixed"]) == 1:
			day, s_short, rep = info["fixed"][0]
			tag = f"{s_short}(편집)" if rep else s_short
			simple_by_day.setdefault(day, []).append(f"{w_name}({tag})")
		else:
			complex_workers.append((wi, info))

	for day, members in sorted(simple_by_day.items()):
		lines.append(f"● {day}일 고정 입력 ({len(members)}명): " + ", ".join(members))

	for _wi, info in complex_workers:
		w_name = str(info["name"])
		parts: list[str] = []
		if info["fixed"]:
			by_shift: dict[tuple[str, bool], list[int]] = {}
			for day, s_short, rep in info["fixed"]:
				by_shift.setdefault((s_short, rep), []).append(day)
			fixed_texts = [("편집 " if rep else "") + f"{s_short}({_compress_days_korean(days)})" for (s_short, rep), days in by_shift.items()]
			parts.append("고정 " + ", ".join(fixed_texts))
		if info["rules"]:
			parts.extend(info["rules"])
		lines.append(f"● {w_name}: " + " + ".join(parts))

	return {"summary": summary, "items": lines, "highlight_cells": h_cells, "highlight_workers": h_workers, "highlight_days": h_days}


def _run_unsat_core_diagnostic(workers: List[Worker], worker_indices: List[int], num_days: int, cfg: dict, locked_assignments: Dict[Tuple[int, int], int | str] | None = None, include_to: bool = True, time_limit: float = 2.5) -> list[dict[str, Any]]:
	locked_assignments = locked_assignments or {}
	special = {str(k): int(v) for k, v in cfg["special_shifts"].items()}
	allow_leave = bool(cfg.get("allow_leave_after_off_night", False))
	use_double = bool(cfg.get("allow_double_night_cycle", False))
	use_em = bool(cfg.get("use_emergency_range", False))
	max_d_lim = max(1, int(cfg.get("max_consecutive_day", DEFAULT_MAX_CONSECUTIVE_DAY)))
	allow_forced = bool(cfg.get("allow_user_forced_rule_violations", False))
	min_d, max_d = int(cfg["em_min_d"] if use_em else cfg["allow_min_d"]), int(cfg["em_max_d"] if use_em else cfg["allow_max_d"])
	min_n, max_n = int(cfg["em_min_n"] if use_em else cfg["allow_min_n"]), int(cfg["em_max_n"] if use_em else cfg["allow_max_n"])
	model, all_s, a_vars, a_meta, x, forced_list = cp_model.CpModel(), [SHIFT_DAY, SHIFT_NIGHT, SHIFT_OFF_NIGHT, SHIFT_OFF, SHIFT_LEAVE], [], {}, {}, []
	def add_a(meta: dict[str, Any]) -> cp_model.IntVar:
		v = model.NewBoolVar(f"da_{len(a_vars)}")
		a_vars.append(v)
		a_meta[v.Index()] = meta
		return v
	for li, oi in enumerate(worker_indices):
		w, wn = workers[oi], workers[oi].name or f"근무자{oi + 1}"
		forced = _collect_forced_assignments(w, num_days)
		rep_days = {ld for (lw, ld), lv in locked_assignments.items() if lw == oi}
		for (lw, ld), lv in locked_assignments.items():
			if lw == oi:
				forced[ld] = lv
		forced_list.append(forced)
		credit = 0
		for d in range(num_days):
			for s in all_s:
				x[li, d, s] = model.NewBoolVar(f"dx_{li}_{d}_{s}")
			val = forced.get(d)
			if not _is_worker_active_on_day(w, d):
				for s in all_s:
					model.Add(x[li, d, s] == 0)
				continue
			if isinstance(val, str):
				credit += special.get(val, 0)
				for s in all_s:
					model.Add(x[li, d, s] == 0)
				continue
			model.Add(sum(x[li, d, s] for s in all_s) == 1)
			if isinstance(val, int):
				model.Add(x[li, d, val] == 1).OnlyEnforceIf(add_a({"type": "fixed_shift", "worker_index": oi, "worker_name": wn, "day": d + 1, "shift": val, "is_repair_edit": d in rep_days}))
			else:
				model.Add(x[li, d, SHIFT_LEAVE] == 0)
		ded = _worker_dedicated_shift(w)
		if ded in ("day", "night"):
			a_ded = add_a({"type": "dedicated_shift", "worker_index": oi, "worker_name": wn, "dedicated": "주간 전담" if ded == "day" else "야간 전담"})
			for d in range(num_days):
				if not _is_worker_active_on_day(w, d):
					continue
				val = forced.get(d)
				if ded == "day" and not (allow_forced and val in (SHIFT_NIGHT, SHIFT_OFF_NIGHT)):
					model.Add(x[li, d, SHIFT_NIGHT] == 0).OnlyEnforceIf(a_ded)
					if val != SHIFT_OFF_NIGHT:
						model.Add(x[li, d, SHIFT_OFF_NIGHT] == 0).OnlyEnforceIf(a_ded)
				elif ded == "night" and not (allow_forced and val == SHIFT_DAY):
					model.Add(x[li, d, SHIFT_DAY] == 0).OnlyEnforceIf(a_ded)
		if w.prev_month_last_day_night:
			a_prev = add_a({"type": "prev_month_night", "worker_index": oi, "worker_name": wn})
			model.Add(x[li, 0, SHIFT_OFF_NIGHT] == 1).OnlyEnforceIf(a_prev)
			if num_days >= 2:
				model.Add(x[li, 1, SHIFT_OFF] == 1).OnlyEnforceIf(a_prev)
		a_cyc = add_a({"type": "night_cycle", "worker_index": oi, "worker_name": wn})
		if not w.prev_month_last_day_night and forced.get(0) != SHIFT_OFF_NIGHT and not isinstance(forced.get(0), str):
			model.Add(x[li, 0, SHIFT_OFF_NIGHT] == 0).OnlyEnforceIf(a_cyc)
		for d in range(num_days - 1):
			if (not _is_worker_active_on_day(w, d + 1) and forced.get(d) == SHIFT_NIGHT) or (allow_forced and _is_forced_double_night_start(forced, d)):
				continue
			if allow_forced and _is_forced_double_night_second(forced, d):
				model.Add(x[li, d + 1, SHIFT_OFF] == 1).OnlyEnforceIf(a_cyc)
				continue
			model.AddBoolOr([x[li, d, SHIFT_NIGHT].Not(), x[li, d + 1, SHIFT_OFF_NIGHT], a_cyc.Not()])
		for d in range(num_days - 1):
			if (not _is_worker_active_on_day(w, d + 1) and (forced.get(d) == SHIFT_OFF_NIGHT or (d > 0 and forced.get(d - 1) == SHIFT_NIGHT))) or (allow_forced and forced.get(d) == SHIFT_OFF_NIGHT and forced.get(d + 1) is not None):
				continue
			opts = [x[li, d + 1, SHIFT_OFF]] + ([x[li, d + 1, SHIFT_LEAVE]] if allow_leave else []) + ([x[li, d + 1, SHIFT_NIGHT]] if use_double and d >= 1 and d + 4 < num_days else [])
			model.AddBoolOr([x[li, d, SHIFT_OFF_NIGHT].Not(), *opts, a_cyc.Not()])
		for d in range(1, num_days):
			if not _is_worker_active_on_day(w, d - 1) and forced.get(d) == SHIFT_OFF_NIGHT:
				continue
			model.AddBoolOr([x[li, d, SHIFT_OFF_NIGHT].Not(), x[li, d - 1, SHIFT_NIGHT], a_cyc.Not()])
		if max_d_lim < num_days:
			a_ds = add_a({"type": "day_streak", "worker_index": oi, "worker_name": wn, "limit": max_d_lim})
			for st in range(0, num_days - max_d_lim):
				win = range(st, st + max_d_lim + 1)
				if not (allow_forced and all(forced.get(day) == SHIFT_DAY for day in win)):
					model.Add(sum(x[li, day, SHIFT_DAY] for day in win) <= max_d_lim).OnlyEnforceIf(a_ds)
				dwin, nd = range(st, st + max_d_lim), st + max_d_lim
				if not (allow_forced and all(forced.get(day) == SHIFT_DAY for day in dwin) and forced.get(nd) == SHIFT_NIGHT):
					model.AddBoolOr([x[li, day, SHIFT_DAY].Not() for day in dwin] + [x[li, nd, SHIFT_NIGHT].Not(), a_ds.Not()])
		tgt_h = 160 if getattr(w, "target_hours", 160) is None else int(w.target_hours)
		eff = sum(8 * (x[li, d, SHIFT_DAY] + x[li, d, SHIFT_NIGHT] + x[li, d, SHIFT_OFF_NIGHT] + x[li, d, SHIFT_LEAVE]) for d in range(num_days)) + credit
		model.Add(eff == tgt_h).OnlyEnforceIf(add_a({"type": "target_hours", "worker_index": oi, "worker_name": wn, "target_hours": tgt_h}))
	if include_to:
		for d in range(num_days):
			if _daily_to_violation_is_user_forced(workers, forced_list, num_days, d, min_d, max_d, min_n, max_n, allow_forced):
				continue
			dc = sum(x[li, d, SHIFT_DAY] for li in range(len(worker_indices)))
			nc = sum(x[li, d, SHIFT_NIGHT] for li in range(len(worker_indices)))
			if min_d > 0:
				model.Add(dc >= min_d).OnlyEnforceIf(add_a({"type": "to_min_day", "day": d + 1, "value": min_d}))
			model.Add(dc <= max_d).OnlyEnforceIf(add_a({"type": "to_max_day", "day": d + 1, "value": max_d}))
			if min_n > 0:
				model.Add(nc >= min_n).OnlyEnforceIf(add_a({"type": "to_min_night", "day": d + 1, "value": min_n}))
			model.Add(nc <= max_n).OnlyEnforceIf(add_a({"type": "to_max_night", "day": d + 1, "value": max_n}))
	model.AddAssumptions(a_vars)
	solver = cp_model.CpSolver()
	solver.parameters.max_time_in_seconds = time_limit
	solver.parameters.num_search_workers = 1
	return [a_meta[i] for i in solver.SufficientAssumptionsForInfeasibility()] if solver.Solve(model) == cp_model.INFEASIBLE else []


def diagnose_infeasibility_with_unsat_core(workers: List[Worker], num_days: int, cfg: dict, locked_assignments: Dict[Tuple[int, int], int | str] | None = None) -> dict[str, Any] | None:
	special = {str(k): int(v) for k, v in cfg["special_shifts"].items()}
	tot_tgt = sum(160 if getattr(w, "target_hours", 160) is None else int(w.target_hours) for w in workers)
	non_to = 0
	for idx, w in enumerate(workers):
		forced = _collect_forced_assignments(w, num_days)
		for (lw, ld), lv in (locked_assignments or {}).items():
			if lw == idx:
				forced[ld] = lv
		for d, val in forced.items():
			if _is_worker_active_on_day(w, d):
				non_to += 8 if val == SHIFT_LEAVE else (special.get(val, 0) if isinstance(val, str) else 0)
	max_d = max(int(cfg["allow_max_d"]), int(cfg["em_max_d"]) if cfg.get("use_emergency_range") else 0)
	max_n = max(int(cfg["allow_max_n"]), int(cfg["em_max_n"]) if cfg.get("use_emergency_range") else 0)
	max_cap = (max_d * num_days + max_n * num_days + max_n * max(0, num_days - 1)) * 8
	if max(0, tot_tgt - non_to) > max_cap:
		sh = max(0, tot_tgt - non_to) - max_cap
		return {"summary": f"전체 목표시간이 최대 배치 가능 시간보다 {sh}시간 많습니다.", "items": [f"● 정규 근무 필요 시간({tot_tgt - non_to}h) > 최대 배치 가능 시간({max_cap}h)", f"● 연가/기타 근무가 최소 {(sh + 7) // 8}일 더 필요하거나 최대 TO를 늘려야 합니다."], "highlight_cells": [], "highlight_workers": [], "highlight_days": []}
	for idx in range(len(workers)):
		core = _run_unsat_core_diagnostic(workers, [idx], num_days, cfg, locked_assignments, include_to=False, time_limit=0.35)
		if core:
			return _format_unsat_core_diagnostics(core, "개인 조건 충돌")
	g_core = _run_unsat_core_diagnostic(workers, list(range(len(workers))), num_days, cfg, locked_assignments, include_to=True, time_limit=3.0)
	return _format_unsat_core_diagnostics(g_core, "전체 근무 조건·TO 충돌") if g_core else None


def _raise_schedule_failure(workers: List[Worker], num_days: int, cfg: dict, status: int, locked_assignments: Dict[Tuple[int, int], int | str] | None = None) -> None:
	diag_msg = diagnose_infeasibility(workers, num_days, cfg)
	unsat = diagnose_infeasibility_with_unsat_core(workers, num_days, cfg, locked_assignments) if status == cp_model.INFEASIBLE else None
	if diag_msg and unsat:
		raise SchedulerError(f"스케줄 생성이 불가능합니다.\n\n[분석 결과]\n{diag_msg}", diagnostics={**unsat, "items": diag_msg.splitlines()})
	if diag_msg:
		raise SchedulerError(f"스케줄 생성이 불가능합니다.\n\n[분석 결과]\n{diag_msg}", diagnostics={"summary": "입력 조건 간 충돌이 감지되었습니다.", "items": diag_msg.splitlines(), "highlight_cells": [], "highlight_workers": [], "highlight_days": []})
	if unsat:
		raise SchedulerError(unsat["summary"] + "\n\n[충돌 조건]\n" + "\n".join(unsat["items"]), diagnostics=unsat)
	if status == cp_model.INFEASIBLE:
		raise SchedulerError("현재 조건으로는 스케줄 생성이 불가능합니다. 기본 TO 설정이나 고정 근무를 완화해 주세요.")
	raise SchedulerError(f"제한 시간 안에 해를 찾지 못했습니다. solver 상태: {_cp_status_name(status)}")


def _validate_solve_inputs(workers: List[Worker], num_days: int, cfg: dict) -> None:
	if not workers:
		raise SchedulerError("근무자 목록이 비어 있습니다.")
	if num_days <= 0:
		raise SchedulerError("일 수가 올바르지 않습니다.")

	allow_min_d, allow_max_d = cfg["allow_min_d"], cfg["allow_max_d"]
	allow_min_n, allow_max_n = cfg["allow_min_n"], cfg["allow_max_n"]
	use_emergency_range = cfg["use_emergency_range"]
	em_min_d, em_max_d = cfg["em_min_d"], cfg["em_max_d"]
	em_min_n, em_max_n = cfg["em_min_n"], cfg["em_max_n"]
	tgt_d, tgt_n = cfg["tgt_d"], cfg["tgt_n"]

	if allow_min_d > allow_max_d or allow_min_n > allow_max_n:
		raise SchedulerError("허용 인원 범위(min/max)가 올바르지 않습니다.")

	if em_min_d > em_max_d or em_min_n > em_max_n:
		raise SchedulerError("예외 인원 범위(min/max)가 올바르지 않습니다.")

	if use_emergency_range and (
		em_min_d > allow_min_d
		or em_max_d < allow_max_d
		or em_min_n > allow_min_n
		or em_max_n < allow_max_n
	):
		raise SchedulerError("예외 범위는 기본 허용 범위를 포함해야 합니다.")

	if tgt_d < allow_min_d or tgt_d > allow_max_d or tgt_n < allow_min_n or tgt_n > allow_max_n:
		raise SchedulerError("목표 인원이 허용 범위를 벗어났습니다. 기본 TO 설정을 확인해 주세요.")


def _attempt_plans(cfg: dict) -> List[dict[str, bool]]:
	allow_double = bool(cfg.get("allow_double_night_cycle", False))
	use_emergency = bool(cfg.get("use_emergency_range", False))
	penalties = _penalty_values_from_cfg(cfg)
	plans: List[dict[str, bool]] = []

	for allow_emergency_range in ([False, True] if use_emergency else [False]):
		for allow_auto_five_off_streaks in (False, True):
			for allow_double_night_cycle in ([False, True] if allow_double else [False]):
				plans.append(
					{
						"allow_emergency_range": allow_emergency_range,
						"allow_auto_five_off_streaks": allow_auto_five_off_streaks,
						"allow_double_night_cycle": allow_double_night_cycle,
					}
				)

	plans.sort(
		key=lambda plan: (
			(int(plan["allow_emergency_range"]) * penalties[PENALTY_KEY_EMERGENCY])
			+ (int(plan["allow_auto_five_off_streaks"]) * penalties[PENALTY_KEY_FIVE_REST])
			+ (int(plan["allow_double_night_cycle"]) * penalties[PENALTY_KEY_DOUBLE_NIGHT]),
			int(plan["allow_emergency_range"]),
			int(plan["allow_auto_five_off_streaks"]),
			int(plan["allow_double_night_cycle"]),
		)
	)
	return plans


def _solve_with_optional_fallback(
	workers: List[Worker],
	num_days: int,
	cfg: dict,
	random_seed: int = 0,
	repair_context: dict[str, Any] | None = None,
	cancel_event: threading.Event | None = None,
) -> Tuple[List[List[int | str]], str, dict[str, Any]]:
	first_status: int | None = None
	last_status: int | None = None
	locked_assignments = (repair_context or {}).get("locked_assignments")
	for plan in _attempt_plans(cfg):
		if cancel_event is not None and cancel_event.is_set():
			raise SchedulerCancelledError("사용자가 요청을 취소했습니다.")
		try:
			schedule, status_str, info = _solve_schedule_attempt(
				workers,
				num_days,
				cfg,
				random_seed,
				allow_auto_five_off_streaks=plan["allow_auto_five_off_streaks"],
				allow_double_night_cycle=plan["allow_double_night_cycle"],
				allow_emergency_range=plan["allow_emergency_range"],
				repair_context=repair_context,
				cancel_event=cancel_event,
			)
		except _SolveAttemptInfeasible as error:
			last_status = error.status
			if first_status is None:
				first_status = error.status
			if error.status != cp_model.INFEASIBLE:
				_raise_schedule_failure(workers, num_days, cfg, error.status, locked_assignments=locked_assignments)
			continue

		info["long_off_streak_fallback_used"] = bool(plan["allow_auto_five_off_streaks"])
		if plan["allow_auto_five_off_streaks"] and first_status is not None:
			info["first_without_long_off_status"] = _cp_status_name(first_status)
		info["double_night_cycle_fallback_used"] = bool(plan["allow_double_night_cycle"])
		info["emergency_range_enabled_in_attempt"] = bool(plan["allow_emergency_range"])
		return schedule, status_str, info

	_raise_schedule_failure(workers, num_days, cfg, last_status or cp_model.UNKNOWN, locked_assignments=locked_assignments)


def solve_schedule(
	workers: List[Worker],
	num_days: int,
	to_cfg: dict | None = None,
	random_seed: int = 0,
	cancel_event: threading.Event | None = None,
) -> Tuple[List[List[int | str]], str, dict[str, Any]]:
	cfg = _build_to_config(to_cfg)
	_validate_solve_inputs(workers, num_days, cfg)
	return _solve_with_optional_fallback(workers, num_days, cfg, random_seed, cancel_event=cancel_event)


def repair_schedule(
	workers: List[Worker],
	num_days: int,
	to_cfg: dict | None,
	baseline_schedule: List[List[int | str]],
	locked_assignments: Dict[Tuple[int, int], int | str],
	random_seed: int = 0,
	cancel_event: threading.Event | None = None,
) -> Tuple[List[List[int | str]], str, dict[str, Any]]:
	cfg = _build_to_config(to_cfg)
	_validate_solve_inputs(workers, num_days, cfg)
	if len(baseline_schedule) != len(workers):
		raise SchedulerError("부분 재생성 기준 결과의 근무자 수가 현재 입력과 다릅니다.")
	for row in baseline_schedule:
		if len(row) != num_days:
			raise SchedulerError("부분 재생성 기준 결과의 날짜 수가 현재 월과 다릅니다.")
	for (worker_index, day), _value in locked_assignments.items():
		if worker_index < 0 or worker_index >= len(workers) or day < 0 or day >= num_days:
			raise SchedulerError("부분 편집한 칸의 위치가 현재 근무표 범위를 벗어났습니다.")

	repair_context = {
		"baseline_schedule": baseline_schedule,
		"locked_assignments": locked_assignments,
	}
	schedule, status_str, info = _solve_with_optional_fallback(
		workers,
		num_days,
		cfg,
		random_seed,
		repair_context=repair_context,
		cancel_event=cancel_event,
	)
	info["repair_mode"] = True
	return schedule, status_str, info


def _solve_schedule_attempt(
	workers: List[Worker],
	num_days: int,
	cfg: dict,
	random_seed: int,
	allow_auto_five_off_streaks: bool,
	allow_double_night_cycle: bool,
	allow_emergency_range: bool,
	repair_context: dict[str, Any] | None = None,
	cancel_event: threading.Event | None = None,
) -> Tuple[List[List[int | str]], str, dict[str, Any]]:
	allow_min_d, allow_max_d = cfg["allow_min_d"], cfg["allow_max_d"]
	allow_min_n, allow_max_n = cfg["allow_min_n"], cfg["allow_max_n"]
	use_emergency_range = bool(allow_emergency_range and cfg["use_emergency_range"])
	em_min_d, em_max_d = cfg["em_min_d"], cfg["em_max_d"]
	em_min_n, em_max_n = cfg["em_min_n"], cfg["em_max_n"]
	tgt_d, tgt_n = cfg["tgt_d"], cfg["tgt_n"]
	special_shifts: Dict[str, int] = {
		str(k): int(v) for k, v in cfg["special_shifts"].items()
	}
	use_preference = cfg["use_preference"]
	allow_leave_after_off_night = cfg["allow_leave_after_off_night"]
	use_double_night_cycle = bool(allow_double_night_cycle and cfg["allow_double_night_cycle"])
	max_consecutive_day = cfg["max_consecutive_day"]
	max_consecutive_rest = cfg["max_consecutive_rest"]
	allow_user_forced_rule_violations = bool(cfg.get("allow_user_forced_rule_violations", False))
	penalties = _penalty_values_from_cfg(cfg)
	repair_context = repair_context or {}
	baseline_schedule = repair_context.get("baseline_schedule")
	locked_assignments: Dict[Tuple[int, int], int | str] = dict(
		repair_context.get("locked_assignments") or {}
	)

	model = cp_model.CpModel()
	assignable_shifts = [SHIFT_DAY, SHIFT_NIGHT, SHIFT_OFF_NIGHT, SHIFT_OFF]
	all_shifts = assignable_shifts + [SHIFT_LEAVE]

	forced_by_worker: List[Dict[int, int | str]] = []
	custom_credit_by_worker: List[int] = []

	for worker in workers:
		forced = _collect_forced_assignments(worker, num_days)
		if allow_user_forced_rule_violations:
			_validate_user_forced_override_patterns(worker, forced, num_days)
		w_idx = len(forced_by_worker)
		for (locked_worker, locked_day), locked_value in locked_assignments.items():
			if locked_worker != w_idx:
				continue
			if locked_value == "":
				raise SchedulerError("부분 편집 값이 비어 있습니다.")
			if locked_day in forced and forced[locked_day] != locked_value:
				raise SchedulerError(
					f"{worker.name or f'근무자{w_idx + 1}'}: {locked_day + 1}일은 입력표에서 이미 고정한 근무와 부분 편집 값이 충돌합니다."
				)
			forced[locked_day] = locked_value
		forced_by_worker.append(forced)

		credit = 0
		for d, val in forced.items():
			if isinstance(val, str):
				if val not in special_shifts:
					raise SchedulerError(
						f"{worker.name}: 기타 근무 '{val}'의 인정 시간이 설정에 없습니다."
					)
				credit += special_shifts[val]
		custom_credit_by_worker.append(credit)

	x = {}
	for w_idx in range(len(workers)):
		for d in range(num_days):
			for s in all_shifts:
				x[w_idx, d, s] = model.NewBoolVar(f"x_w{w_idx}_d{d}_s{s}")

	double_night_cycle_vars: list[tuple[int, int, cp_model.IntVar]] = []

	for w_idx, worker in enumerate(workers):
		forced = forced_by_worker[w_idx]
		for d in range(num_days):
			forced_value = forced.get(d)
			is_outside = False
			if worker.start_day is not None and d < worker.start_day:
				is_outside = True
			if worker.end_day is not None and d > worker.end_day:
				is_outside = True

			if is_outside:
				if forced_value is not None:
					raise SchedulerError(
						f"{worker.name or f'근무자{w_idx + 1}'}: 근무 기간 밖인 {d + 1}일에 고정 근무가 지정되었습니다."
					)
				for s in all_shifts:
					model.Add(x[w_idx, d, s] == 0)
				continue

			if isinstance(forced_value, str):
				for s in all_shifts:
					model.Add(x[w_idx, d, s] == 0)
			else:
				model.Add(sum(x[w_idx, d, s] for s in all_shifts) == 1)

				if isinstance(forced_value, int):
					model.Add(x[w_idx, d, forced_value] == 1)
				else:
					model.Add(x[w_idx, d, SHIFT_LEAVE] == 0)

			dedicated_shift = _worker_dedicated_shift(worker)
			dedicated_override = (
				allow_user_forced_rule_violations
				and isinstance(forced_value, int)
				and (
					(dedicated_shift == "day" and forced_value in (SHIFT_NIGHT, SHIFT_OFF_NIGHT))
					or (dedicated_shift == "night" and forced_value == SHIFT_DAY)
				)
			)
			if dedicated_shift == "day":
				if not dedicated_override:
					model.Add(x[w_idx, d, SHIFT_NIGHT] == 0)
					if forced_value != SHIFT_OFF_NIGHT:
						model.Add(x[w_idx, d, SHIFT_OFF_NIGHT] == 0)
			elif dedicated_shift == "night":
				if not dedicated_override:
					model.Add(x[w_idx, d, SHIFT_DAY] == 0)

		if worker.prev_month_last_day_night:
			if isinstance(forced.get(0), str):
				raise SchedulerError(
					f"{worker.name}: 지난달 말 야간 처리와 1일 기타 근무가 충돌합니다."
				)
			model.Add(x[w_idx, 0, SHIFT_OFF_NIGHT] == 1)

			if num_days >= 2:
				if isinstance(forced.get(1), str):
					raise SchedulerError(
						f"{worker.name}: 지난달 말 야간 처리와 2일 기타 근무가 충돌합니다."
					)
				model.Add(x[w_idx, 1, SHIFT_OFF] == 1)
		else:
			if forced.get(0) not in (SHIFT_OFF_NIGHT,) and not isinstance(forced.get(0), str):
				model.Add(x[w_idx, 0, SHIFT_OFF_NIGHT] == 0)

		for d in range(num_days - 1):
			if not _is_worker_active_on_day(worker, d + 1) and forced.get(d) == SHIFT_NIGHT:
				continue
			if allow_user_forced_rule_violations and _is_forced_double_night_start(forced, d):
				continue
			if allow_user_forced_rule_violations and _is_forced_double_night_second(forced, d):
				if d + 1 >= num_days:
					raise SchedulerError(f"{worker.name or f'근무자{w_idx + 1}'}: 야간 2연속 뒤에는 휴무가 필요합니다.")
				model.Add(x[w_idx, d + 1, SHIFT_OFF] == 1)
				continue
			model.AddBoolOr([
				x[w_idx, d, SHIFT_NIGHT].Not(),
				x[w_idx, d + 1, SHIFT_OFF_NIGHT],
			])

		for d in range(num_days - 1):
			if not _is_worker_active_on_day(worker, d + 1) and (forced.get(d) == SHIFT_OFF_NIGHT or (d > 0 and forced.get(d - 1) == SHIFT_NIGHT)):
				continue
			if (
				allow_user_forced_rule_violations
				and forced.get(d) == SHIFT_OFF_NIGHT
				and forced.get(d + 1) is not None
			):
				continue
			allowed_after_off_night = [x[w_idx, d + 1, SHIFT_OFF]]
			if allow_leave_after_off_night:
				allowed_after_off_night.append(x[w_idx, d + 1, SHIFT_LEAVE])
			can_double_cycle = use_double_night_cycle and d >= 1 and d + 4 < num_days
			if can_double_cycle:
				allowed_after_off_night.append(x[w_idx, d + 1, SHIFT_NIGHT])
				double_cycle = model.NewBoolVar(f"double_night_cycle_w{w_idx}_d{d}")
				model.AddBoolAnd([
					x[w_idx, d, SHIFT_OFF_NIGHT],
					x[w_idx, d + 1, SHIFT_NIGHT],
				]).OnlyEnforceIf(double_cycle)
				model.AddBoolOr([
					x[w_idx, d, SHIFT_OFF_NIGHT].Not(),
					x[w_idx, d + 1, SHIFT_NIGHT].Not(),
					double_cycle,
				])
				model.Add(x[w_idx, d + 2, SHIFT_OFF_NIGHT] == 1).OnlyEnforceIf(double_cycle)
				for rest_day in (d + 3, d + 4):
					rest_options = [x[w_idx, rest_day, SHIFT_OFF]]
					if allow_leave_after_off_night:
						rest_options.append(x[w_idx, rest_day, SHIFT_LEAVE])
					model.Add(sum(rest_options) == 1).OnlyEnforceIf(double_cycle)
				double_night_cycle_vars.append((w_idx, d, double_cycle))
			model.AddBoolOr([
				x[w_idx, d, SHIFT_OFF_NIGHT].Not(),
				*allowed_after_off_night,
			])

		for d in range(1, num_days):
			if not _is_worker_active_on_day(worker, d - 1) and forced.get(d) == SHIFT_OFF_NIGHT:
				continue
			model.AddBoolOr([
				x[w_idx, d, SHIFT_OFF_NIGHT].Not(),
				x[w_idx, d - 1, SHIFT_NIGHT],
			])

	day_counts = []
	night_counts = []
	emergency_used_by_day = []
	for d in range(num_days):
		day_cnt = sum(x[w_idx, d, SHIFT_DAY] for w_idx in range(len(workers)))
		night_cnt = sum(x[w_idx, d, SHIFT_NIGHT] for w_idx in range(len(workers)))

		if use_emergency_range:
			emergency_used = model.NewBoolVar(f"emergency_used_d{d}")
			if not _daily_to_violation_is_user_forced(
				workers,
				forced_by_worker,
				num_days,
				d,
				allow_min_d if not allow_emergency_range else em_min_d,
				allow_max_d if not allow_emergency_range else em_max_d,
				allow_min_n if not allow_emergency_range else em_min_n,
				allow_max_n if not allow_emergency_range else em_max_n,
				allow_user_forced_rule_violations,
			):
				model.Add(day_cnt >= allow_min_d).OnlyEnforceIf(emergency_used.Not())
				model.Add(day_cnt <= allow_max_d).OnlyEnforceIf(emergency_used.Not())
				model.Add(night_cnt >= allow_min_n).OnlyEnforceIf(emergency_used.Not())
				model.Add(night_cnt <= allow_max_n).OnlyEnforceIf(emergency_used.Not())
				model.Add(day_cnt >= em_min_d).OnlyEnforceIf(emergency_used)
				model.Add(day_cnt <= em_max_d).OnlyEnforceIf(emergency_used)
				model.Add(night_cnt >= em_min_n).OnlyEnforceIf(emergency_used)
				model.Add(night_cnt <= em_max_n).OnlyEnforceIf(emergency_used)
			emergency_used_by_day.append(emergency_used)
		else:
			if not _daily_to_violation_is_user_forced(
				workers,
				forced_by_worker,
				num_days,
				d,
				allow_min_d,
				allow_max_d,
				allow_min_n,
				allow_max_n,
				allow_user_forced_rule_violations,
			):
				model.Add(day_cnt >= allow_min_d)
				model.Add(day_cnt <= allow_max_d)
				model.Add(night_cnt >= allow_min_n)
				model.Add(night_cnt <= allow_max_n)

		day_counts.append(day_cnt)
		night_counts.append(night_cnt)

	objective_terms = []

	_add_day_streak_policy(
		model,
		x,
		workers,
		forced_by_worker,
		num_days,
		objective_terms,
		max_consecutive_day,
		penalties[PENALTY_KEY_DAY_STREAK],
		allow_user_forced_rule_violations,
	)

	_add_day_rest_shape_policy(
		model,
		x,
		workers,
		num_days,
		objective_terms,
		max_consecutive_day,
		em_max_n if use_emergency_range else allow_max_n,
	)

	_add_rest_streak_policy(
		model,
		x,
		workers,
		forced_by_worker,
		num_days,
		objective_terms,
		allow_auto_five_off_streaks,
		max_consecutive_rest,
		penalties[PENALTY_KEY_FIVE_REST],
	)

	if baseline_schedule is not None:
		for w_idx, worker in enumerate(workers):
			for d in range(num_days):
				if not _is_worker_active_on_day(worker, d):
					continue
				baseline_value = baseline_schedule[w_idx][d]
				if baseline_value not in all_shifts:
					continue
				changed = model.NewBoolVar(f"repair_changed_w{w_idx}_d{d}")
				model.Add(x[w_idx, d, baseline_value] == 0).OnlyEnforceIf(changed)
				model.Add(x[w_idx, d, baseline_value] == 1).OnlyEnforceIf(changed.Not())
				objective_terms.append(changed * REPAIR_CHANGE_PENALTY)

	if use_emergency_range:
		for emergency_used in emergency_used_by_day:
			objective_terms.append(emergency_used * penalties[PENALTY_KEY_EMERGENCY])

	if use_double_night_cycle:
		for _w_idx, _day, double_cycle in double_night_cycle_vars:
			objective_terms.append(double_cycle * penalties[PENALTY_KEY_DOUBLE_NIGHT])

	for d in range(num_days):
		day_dev = model.NewIntVar(0, len(workers), f"day_dev_{d}")
		night_dev = model.NewIntVar(0, len(workers), f"night_dev_{d}")
		model.AddAbsEquality(day_dev, day_counts[d] - tgt_d)
		model.AddAbsEquality(night_dev, night_counts[d] - tgt_n)
		objective_terms.append(day_dev * TO_TARGET_DEVIATION_PENALTY)
		objective_terms.append(night_dev * TO_TARGET_DEVIATION_PENALTY)

	day_totals = []
	for w_idx, worker in enumerate(workers):
		day_total = model.NewIntVar(0, num_days, f"day_total_w{w_idx}")
		model.Add(day_total == sum(x[w_idx, d, SHIFT_DAY] for d in range(num_days)))
		day_totals.append(day_total)

		effective_hours = sum(
			8 * x[w_idx, d, SHIFT_DAY]
			+ 8 * x[w_idx, d, SHIFT_NIGHT]
			+ 8 * x[w_idx, d, SHIFT_OFF_NIGHT]
			+ 8 * x[w_idx, d, SHIFT_LEAVE]
			for d in range(num_days)
		) + custom_credit_by_worker[w_idx]
		raw_target_hours = getattr(worker, "target_hours", 160)
		target_hours = 160 if raw_target_hours is None else int(raw_target_hours)
		model.Add(effective_hours == target_hours)

		if use_preference:
			pref = str(getattr(worker, "shift_preference", "") or "").lower()
			if pref in ("day", "주간선호"):
				objective_terms.append(
					sum(x[w_idx, d, SHIFT_NIGHT] for d in range(num_days)) * PREFERENCE_MISMATCH_PENALTY
				)
			elif pref in ("night", "야간선호"):
				objective_terms.append(
					sum(x[w_idx, d, SHIFT_DAY] for d in range(num_days)) * PREFERENCE_MISMATCH_PENALTY
				)

	comparable = [dt for w, dt in zip(workers, day_totals) if _worker_dedicated_shift(w) == "" and (w.start_day is None or w.start_day == 0) and (w.end_day is None or w.end_day == num_days - 1)]
	if len(comparable) >= 2:
		max_day = model.NewIntVar(0, num_days, "max_day_total")
		min_day = model.NewIntVar(0, num_days, "min_day_total")
		day_gap = model.NewIntVar(0, num_days, "day_gap")
		model.AddMaxEquality(max_day, comparable)
		model.AddMinEquality(min_day, comparable)
		model.Add(day_gap == max_day - min_day)
		objective_terms.append(day_gap * DAY_WORKLOAD_GAP_PENALTY)

	model.Minimize(sum(objective_terms))

	solver = cp_model.CpSolver()
	solver.parameters.max_time_in_seconds = SOLVER_MAX_TIME_SECONDS
	solver.parameters.random_seed = int(random_seed)
	solver.parameters.randomize_search = True
	solver.parameters.num_search_workers = 8

	status = _solve_model_with_cancel(solver, model, cancel_event)

	if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
		raise _SolveAttemptInfeasible(status)

	schedule: List[List[int | str]] = []
	for w_idx in range(len(workers)):
		forced = forced_by_worker[w_idx]
		row: List[int | str] = []
		for d in range(num_days):
			forced_value = forced.get(d)
			if (workers[w_idx].start_day is not None and d < workers[w_idx].start_day) or (
				workers[w_idx].end_day is not None and d > workers[w_idx].end_day
			):
				row.append("")
				continue
			if isinstance(forced_value, str):
				row.append(forced_value)
				continue

			assigned = SHIFT_OFF
			for s in all_shifts:
				if solver.Value(x[w_idx, d, s]) == 1:
					assigned = s
					break
			row.append(assigned)
		schedule.append(row)

	invalid_night_after_day_streak = _find_night_after_max_day_streak(
		schedule,
		workers,
		max_consecutive_day,
		forced_by_worker=forced_by_worker,
		allow_user_forced_rule_violations=allow_user_forced_rule_violations,
	)
	if invalid_night_after_day_streak is not None:
		w_idx, start = invalid_night_after_day_streak
		label = workers[w_idx].name or f"근무자{w_idx + 1}"
		raise SchedulerError(
			f"{label}: {start + 1}일부터 {max_consecutive_day}일 연속 주간 뒤 야간이 배정되어 규칙에 위배됩니다."
		)

	status_str = "OPTIMAL" if status == cp_model.OPTIMAL else "FEASIBLE"
	info: dict[str, Any] = {
		"emergency_days": [],
		"double_night_cycle_days": [],
		"double_night_cycle_used": False,
		"double_night_cycle_fallback_used": use_double_night_cycle,
		"double_night_cycle_policy": "enabled" if use_double_night_cycle else "disabled",
		"emergency_range_enabled_in_attempt": use_emergency_range,
		"long_off_streak_fallback_used": allow_auto_five_off_streaks,
		"long_off_streak_policy": "fallback" if allow_auto_five_off_streaks else "strict",
		"attempt_status": status_str,
	}
	if baseline_schedule is not None:
		changed_cells = []
		for w_idx, row in enumerate(schedule):
			for d, value in enumerate(row):
				if baseline_schedule[w_idx][d] != value:
					changed_cells.append(
						{
							"worker_index": w_idx,
							"day": d + 1,
							"from": baseline_schedule[w_idx][d],
							"to": value,
							"user_locked": (w_idx, d) in locked_assignments,
						}
					)
		info["repair_changed_cells"] = changed_cells
		info["repair_changed_count"] = len(changed_cells)
		info["repair_locked_count"] = len(locked_assignments)
	if use_emergency_range:
		info["emergency_days"] = [
			day + 1
			for day, emergency_used in enumerate(emergency_used_by_day)
			if solver.Value(emergency_used) == 1
		]
	if use_double_night_cycle:
		info["double_night_cycle_days"] = [
			{
				"worker_index": w_idx,
				"start_day": off_night_day,
				"end_day": off_night_day + 3,
			}
			for w_idx, off_night_day, double_cycle in double_night_cycle_vars
			if solver.Value(double_cycle) == 1
		]
		info["double_night_cycle_used"] = bool(info["double_night_cycle_days"])
	return schedule, status_str, info
