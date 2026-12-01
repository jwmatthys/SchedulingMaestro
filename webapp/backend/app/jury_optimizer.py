"""Deterministic, persistence-independent Jury scheduling core."""

from dataclasses import dataclass, replace
from collections.abc import Iterable
from datetime import date
from uuid import UUID

from .jury_optimizer_contract import (
    MINUTES_PER_DAY,
    BreakEntry,
    ConflictExplanation,
    DiagnosticSeverity,
    FinalizedAccompanistAssignmentFact,
    JuryAvailabilityWindow,
    JuryOptimizerInput,
    JuryPanelTimingConfiguration,
    JuryScheduleResult,
    MealBreakEntry,
    OptimizerDiagnostic,
    ScheduleEntry,
    ScheduledLesson,
    UnscheduledLesson,
    UnscheduledReasonCode,
)


@dataclass
class _PanelState:
    panel_uuid: UUID
    jury_date: date
    timing: JuryPanelTimingConfiguration
    lessons: list[FinalizedAccompanistAssignmentFact]
    cursor_minute: int = 0
    juries_since_break: int = 0


@dataclass(frozen=True)
class _Placement:
    start_minute: int
    end_minute: int
    events_before: tuple[ScheduleEntry, ...]
    juries_since_break: int


@dataclass(frozen=True)
class _PlacementFailure:
    reason: UnscheduledReasonCode
    blocking_lesson_uuids: tuple[UUID, ...] = ()


@dataclass(frozen=True)
class _Context:
    timings_by_panel: dict[UUID, JuryPanelTimingConfiguration]
    dates_by_panel: dict[UUID, date]
    lessons_by_panel: dict[UUID, list[FinalizedAccompanistAssignmentFact]]
    windows_by_person_date: dict[tuple[UUID, date], list[JuryAvailabilityWindow]]


@dataclass(frozen=True)
class _Run:
    schedule_entries: tuple[ScheduleEntry, ...]
    unscheduled: tuple[UnscheduledLesson, ...]
    diagnostics: tuple[OptimizerDiagnostic, ...]
    conflicts: tuple[ConflictExplanation, ...]


@dataclass(frozen=True)
class _Candidate:
    starts: dict[UUID, int]
    run: _Run
    score: tuple


# Each minute away from a Panel's Preferred Start costs as much as 6 minutes of Pianist time.
PREFERRED_START_PENALTY_PER_MINUTE = 6
_VARIANTS = (0, 1)
_MAX_SEARCH_PASSES = 3
_MAX_SEARCH_RUNS = 160
_MAX_CANDIDATE_STARTS = 24
_MAX_REARRANGEMENT_CANDIDATES = 4000


def total_pianist_minutes(lessons: Iterable[ScheduledLesson]) -> int:
    """Total Pianist Hours in minutes: per Pianist and Jury Date, last end minus first start."""
    spans: dict[tuple[UUID, date], tuple[int, int]] = {}
    for lesson in lessons:
        if lesson.pianist_person_uuid is None:
            continue
        key = (lesson.pianist_person_uuid, lesson.jury_date)
        first, last = spans.get(key, (lesson.start_minute, lesson.end_minute))
        spans[key] = (min(first, lesson.start_minute), max(last, lesson.end_minute))
    return sum(last - first for first, last in spans.values())


def _internal_idle_minutes(entries: Iterable[ScheduleEntry]) -> int:
    """Per Panel, minutes between its first Jury start and last Jury end not used by a Jury or break."""
    juries: dict[tuple[UUID, date], list[ScheduledLesson]] = {}
    breaks: dict[tuple[UUID, date], set[tuple[int, int]]] = {}
    for entry in entries:
        key = (entry.panel_uuid, entry.jury_date)
        if isinstance(entry, ScheduledLesson):
            juries.setdefault(key, []).append(entry)
        else:
            breaks.setdefault(key, set()).add((entry.start_minute, entry.end_minute))
    idle = 0
    for key, panel_juries in juries.items():
        first = min(item.start_minute for item in panel_juries)
        last = max(item.end_minute for item in panel_juries)
        busy = sum(item.end_minute - item.start_minute for item in panel_juries)
        busy += sum(
            max(0, min(end, last) - max(start, first))
            for start, end in breaks.get(key, ())
        )
        idle += max(0, last - first - busy)
    return idle


def _preferred_start_distance(context: _Context, lessons: Iterable[ScheduledLesson]) -> int:
    first_start: dict[UUID, int] = {}
    for lesson in lessons:
        first_start[lesson.panel_uuid] = min(first_start.get(lesson.panel_uuid, lesson.start_minute), lesson.start_minute)
    return sum(
        abs(start - context.timings_by_panel[panel_uuid].preferred_start_minute)
        for panel_uuid, start in first_start.items()
    )


def _room_change_pairs(
    context: _Context, lessons: Iterable[ScheduledLesson],
) -> list[tuple[ScheduledLesson, ScheduledLesson]]:
    bookings: dict[tuple[UUID, date], list[ScheduledLesson]] = {}
    for lesson in lessons:
        if lesson.pianist_person_uuid is not None:
            bookings.setdefault((lesson.pianist_person_uuid, lesson.jury_date), []).append(lesson)
    changes = []
    for entries in bookings.values():
        entries.sort(key=lambda entry: (entry.start_minute, entry.end_minute, entry.source_lesson_uuid.hex))
        for first, second in zip(entries, entries[1:]):
            first_room = " ".join(context.timings_by_panel[first.panel_uuid].room.split()).casefold()
            second_room = " ".join(context.timings_by_panel[second.panel_uuid].room.split()).casefold()
            if first_room and second_room and first_room != second_room:
                changes.append((first, second))
    return changes


def _room_changes(context: _Context, lessons: Iterable[ScheduledLesson]) -> int:
    return len(_room_change_pairs(context, lessons))


class DeterministicJuryOptimizer:
    """Schedule each Panel on a finite minute horizon with fixed Pianist bookings."""

    def optimize(self, inputs: JuryOptimizerInput) -> JuryScheduleResult:
        facts_by_lesson = {fact.source_lesson_uuid: fact for fact in inputs.accompanist_assignments}
        entries_by_lesson = {entry.source_lesson_uuid: entry for entry in inputs.jury_lesson_entries}
        dates_by_panel = {item.panel_uuid: item.jury_date for item in inputs.panel_dates}
        timings_by_panel = {item.panel_uuid: item for item in inputs.panel_timings}
        windows_by_person_date: dict[tuple[UUID, date], list[JuryAvailabilityWindow]] = {}
        for window in inputs.pianist_availability_windows:
            windows_by_person_date.setdefault((window.pianist_person_uuid, window.jury_date), []).append(window)
        for windows in windows_by_person_date.values():
            windows.sort(key=lambda item: (item.start_minute, item.end_minute))

        lessons_by_panel: dict[UUID, list[FinalizedAccompanistAssignmentFact]] = {
            panel_uuid: [] for panel_uuid in timings_by_panel
        }
        for fact in inputs.accompanist_assignments:
            if not fact.jury_required:
                continue
            lesson_entry = entries_by_lesson[fact.source_lesson_uuid]
            lessons_by_panel[lesson_entry.panel_uuid].append(fact)

        for panel_lessons in lessons_by_panel.values():
            panel_lessons.sort(key=lambda fact: fact.source_lesson_uuid.hex)
        context = _Context(
            timings_by_panel=timings_by_panel,
            dates_by_panel=dates_by_panel,
            lessons_by_panel=lessons_by_panel,
            windows_by_person_date=windows_by_person_date,
        )
        best = self._improve_room_changes(context, self._search(context))
        schedule_entries = list(best.run.schedule_entries)
        unscheduled = list(best.run.unscheduled)
        schedule_entries.sort(key=self._event_order_key)
        unscheduled.sort(key=lambda item: item.source_lesson_uuid.hex)
        required_lesson_uuids = tuple(sorted(
            (fact.source_lesson_uuid for fact in inputs.accompanist_assignments if fact.jury_required),
            key=lambda item: item.hex,
        ))
        return JuryScheduleResult(
            session_uuid=inputs.accompanist_result.session_uuid,
            source_result_uuid=inputs.accompanist_result.result_uuid,
            source_contract_id=inputs.accompanist_result.contract_id,
            source_contract_version=inputs.accompanist_result.contract_version,
            source_revision=inputs.accompanist_result.source_revision,
            jury_input_revision=inputs.readiness.jury_input_revision,
            required_lesson_uuids=required_lesson_uuids,
            schedule_entries=tuple(schedule_entries),
            unscheduled_lessons=tuple(unscheduled),
            diagnostics=best.run.diagnostics,
            conflict_explanations=best.run.conflicts,
        )

    def _search(self, context: "_Context") -> "_Candidate":
        """Select the lexicographically best schedule among deterministic constructions.

        Each construction places lessons greedily with fixed Panel start minutes. The search
        tries every selection variant at the Earliest and Preferred Start baselines, then
        moves one Panel start at a time (never before Earliest Start) while the objective
        improves. The run budget is a fixed count, not a clock, so results are repeatable.
        """
        panel_order = [
            panel_uuid for panel_uuid in sorted(context.timings_by_panel, key=lambda item: item.hex)
            if context.lessons_by_panel[panel_uuid]
        ]
        runs = 0

        def attempt(starts: dict[UUID, int], variant: int) -> _Candidate:
            nonlocal runs
            runs += 1
            run = self._run(context, starts, variant)
            return _Candidate(dict(starts), run, self._score(context, run))

        earliest = {uuid: context.timings_by_panel[uuid].earliest_start_minute for uuid in panel_order}
        preferred = {uuid: context.timings_by_panel[uuid].preferred_start_minute for uuid in panel_order}
        best: _Candidate | None = None
        for starts in (earliest, preferred):
            for variant in _VARIANTS:
                candidate = attempt(starts, variant)
                if best is None or candidate.score < best.score:
                    best = candidate
        assert best is not None

        for _ in range(_MAX_SEARCH_PASSES):
            improved = False
            for panel_uuid in panel_order:
                for start in self._candidate_starts(context, panel_uuid, best):
                    if start == best.starts[panel_uuid]:
                        continue
                    for variant in _VARIANTS:
                        if runs >= _MAX_SEARCH_RUNS:
                            return best
                        candidate = attempt({**best.starts, panel_uuid: start}, variant)
                        if candidate.score < best.score:
                            best = candidate
                            improved = True
            if not improved:
                break
        return best

    @staticmethod
    def _candidate_starts(context: "_Context", panel_uuid: UUID, best: "_Candidate") -> list[int]:
        timing = context.timings_by_panel[panel_uuid]
        jury_date = context.dates_by_panel[panel_uuid]
        duration = timing.jury_length_minutes
        panel_pianists: dict[UUID, int] = {}
        for fact in context.lessons_by_panel[panel_uuid]:
            if fact.assigned_pianist is not None:
                person = fact.assigned_pianist.person_uuid
                panel_pianists[person] = panel_pianists.get(person, 0) + 1
        starts = {timing.earliest_start_minute, timing.preferred_start_minute}
        for person, count in panel_pianists.items():
            for window in context.windows_by_person_date.get((person, jury_date), ()):
                starts.add(window.start_minute)
                starts.update(window.end_minute - step * duration for step in range(1, count + 1))
        for entry in best.run.schedule_entries:
            if (
                isinstance(entry, ScheduledLesson)
                and entry.jury_date == jury_date
                and entry.panel_uuid != panel_uuid
                and entry.pianist_person_uuid in panel_pianists
            ):
                count = panel_pianists[entry.pianist_person_uuid]
                starts.add(entry.end_minute)
                starts.update(entry.start_minute - step * duration for step in range(1, count + 1))
        ordered = sorted(
            start for start in starts
            if timing.earliest_start_minute <= start and start + duration <= MINUTES_PER_DAY
        )
        if len(ordered) > _MAX_CANDIDATE_STARTS:
            ordered = [ordered[index * len(ordered) // _MAX_CANDIDATE_STARTS] for index in range(_MAX_CANDIDATE_STARTS)]
        return ordered

    @staticmethod
    def _score(context: "_Context", run: "_Run") -> tuple:
        """Lexicographic objective; lower is better.

        1. Negative scheduled count, 2. Pianist cost (Total Pianist Hours in minutes plus the
        Preferred Start penalty), 3. internal Panel idle minutes, 4. room changes,
        5. a stable schedule signature so equal objectives resolve identically on every run.
        """
        lessons = [entry for entry in run.schedule_entries if isinstance(entry, ScheduledLesson)]
        return (
            -len(lessons),
            total_pianist_minutes(lessons)
            + PREFERRED_START_PENALTY_PER_MINUTE * _preferred_start_distance(context, lessons),
            _internal_idle_minutes(run.schedule_entries),
            _room_changes(context, lessons),
            tuple(sorted(
                (entry.jury_date.toordinal(), entry.start_minute, entry.panel_uuid.hex, entry.source_lesson_uuid.hex)
                for entry in lessons
            )),
        )

    def _improve_room_changes(self, context: "_Context", best: "_Candidate") -> "_Candidate":
        """Try bounded Panel-local moves and swaps, with one cross-Panel conflict repair."""
        attempts = 0
        while attempts < _MAX_REARRANGEMENT_CANDIDATES:
            entries = tuple(best.run.schedule_entries)
            changes = _room_change_pairs(
                context, (entry for entry in entries if isinstance(entry, ScheduledLesson))
            )
            if not changes:
                return best
            affected = {entry.source_lesson_uuid for pair in changes for entry in pair}
            lessons = sorted(
                (entry for entry in entries if isinstance(entry, ScheduledLesson)),
                key=lambda entry: (
                    entry.source_lesson_uuid not in affected,
                    entry.panel_uuid.hex,
                    entry.start_minute,
                    entry.source_lesson_uuid.hex,
                ),
            )
            improved = False
            swaps_tried: set[tuple[UUID, UUID]] = set()
            for first in lessons:
                moves = [(first, start) for start in self._move_starts(first, entries)]
                for second in lessons:
                    pair = tuple(sorted((first.source_lesson_uuid, second.source_lesson_uuid)))
                    if (
                        first is not second
                        and second.panel_uuid == first.panel_uuid
                        and second.jury_date == first.jury_date
                        and pair not in swaps_tried
                    ):
                        swaps_tried.add(pair)
                        moves.append((second, first.start_minute))
                for target, start in moves:
                    if attempts >= _MAX_REARRANGEMENT_CANDIDATES:
                        return best
                    attempts += 1
                    if target is first:
                        candidate = self._move_lesson(context, entries, first, start)
                    else:
                        candidate = self._swap_lessons(context, entries, first, target)
                    if candidate is None:
                        continue
                    conflict = self._booking_conflict(candidate)
                    if conflict is None:
                        improved_candidate = self._better_rearrangement(context, best, candidate)
                        if improved_candidate is not None:
                            best = improved_candidate
                            improved = True
                    else:
                        for lesson in conflict:
                            for repair_start in self._move_starts(lesson, candidate):
                                if attempts >= _MAX_REARRANGEMENT_CANDIDATES:
                                    return best
                                attempts += 1
                                repair = self._move_lesson(context, candidate, lesson, repair_start)
                                if repair is not None and self._booking_conflict(repair) is None:
                                    improved_candidate = self._better_rearrangement(context, best, repair)
                                    if improved_candidate is not None:
                                        best = improved_candidate
                                        improved = True
                                        break
                            if improved:
                                break
                    if improved:
                        break
                if improved:
                    break
            if not improved:
                break
        return best

    def _better_rearrangement(
        self, context: "_Context", best: "_Candidate", schedule: tuple[ScheduleEntry, ...],
    ) -> "_Candidate | None":
        run = replace(best.run, schedule_entries=schedule)
        score = self._score(context, run)
        return _Candidate(best.starts, run, score) if score[:4] < best.score[:4] else None

    @staticmethod
    def _move_starts(lesson: ScheduledLesson, entries: tuple[ScheduleEntry, ...]) -> list[int]:
        panel_entries = [
            entry for entry in entries
            if entry.panel_uuid == lesson.panel_uuid and entry.jury_date == lesson.jury_date
        ]
        panel_lessons = [entry for entry in panel_entries if isinstance(entry, ScheduledLesson)]
        first = min(entry.start_minute for entry in panel_lessons)
        last = max(entry.end_minute for entry in panel_lessons)
        duration = lesson.end_minute - lesson.start_minute
        starts = {
            candidate
            for entry in panel_entries
            for candidate in (entry.start_minute, entry.end_minute, entry.start_minute - duration, entry.end_minute - duration)
            if first <= candidate and candidate + duration <= last and candidate != lesson.start_minute
        }
        return sorted(starts)

    @staticmethod
    def _placement_is_legal(
        context: "_Context", entries: tuple[ScheduleEntry, ...], lesson: ScheduledLesson, start: int,
    ) -> bool:
        duration = lesson.end_minute - lesson.start_minute
        end = start + duration
        timing = context.timings_by_panel[lesson.panel_uuid]
        if start < timing.earliest_start_minute or end > MINUTES_PER_DAY:
            return False
        if timing.meal_break and start < timing.meal_break.end_minute and timing.meal_break.start_minute < end:
            return False
        if lesson.pianist_person_uuid is not None and not any(
            window.start_minute <= start and end <= window.end_minute
            for window in context.windows_by_person_date.get((lesson.pianist_person_uuid, lesson.jury_date), ())
        ):
            return False
        panel_entries = [
            entry for entry in entries
            if entry.panel_uuid == lesson.panel_uuid and entry.jury_date == lesson.jury_date
        ]
        breaks = [entry for entry in panel_entries if not isinstance(entry, ScheduledLesson)]
        # Keep each Jury on the same side of each break, preserving periodic break counts.
        if any((entry.end_minute <= lesson.start_minute) != (entry.end_minute <= start) for entry in breaks):
            return False
        return not any(
            start < entry.end_minute and entry.start_minute < end for entry in panel_entries
        )

    def _move_lesson(
        self, context: "_Context", entries: tuple[ScheduleEntry, ...], lesson: ScheduledLesson, start: int,
    ) -> tuple[ScheduleEntry, ...] | None:
        remaining = tuple(entry for entry in entries if entry is not lesson)
        if not self._placement_is_legal(context, remaining, lesson, start):
            return None
        return (*remaining, replace(lesson, start_minute=start, end_minute=start + lesson.end_minute - lesson.start_minute))

    def _swap_lessons(
        self, context: "_Context", entries: tuple[ScheduleEntry, ...], first: ScheduledLesson, second: ScheduledLesson,
    ) -> tuple[ScheduleEntry, ...] | None:
        remaining = tuple(entry for entry in entries if entry is not first and entry is not second)
        if not (
            self._placement_is_legal(context, remaining, first, second.start_minute)
            and self._placement_is_legal(context, remaining, second, first.start_minute)
        ):
            return None
        return (
            *remaining,
            replace(first, start_minute=second.start_minute, end_minute=second.end_minute),
            replace(second, start_minute=first.start_minute, end_minute=first.end_minute),
        )

    @staticmethod
    def _booking_conflict(entries: tuple[ScheduleEntry, ...]) -> tuple[ScheduledLesson, ScheduledLesson] | None:
        lessons = sorted(
            (entry for entry in entries if isinstance(entry, ScheduledLesson)),
            key=lambda entry: (entry.jury_date, entry.start_minute, entry.source_lesson_uuid.hex),
        )
        for index, first in enumerate(lessons):
            for second in lessons[index + 1:]:
                if second.jury_date != first.jury_date or second.start_minute >= first.end_minute:
                    break
                if (
                    first.student_person_uuid == second.student_person_uuid
                    or first.pianist_person_uuid is not None
                    and first.pianist_person_uuid == second.pianist_person_uuid
                ):
                    return first, second
        return None

    def _run(self, context: "_Context", start_overrides: dict[UUID, int], variant: int) -> "_Run":
        windows_by_person_date = context.windows_by_person_date
        panel_states: list[_PanelState] = []
        for panel_uuid in sorted(context.timings_by_panel, key=lambda item: item.hex):
            timing = context.timings_by_panel[panel_uuid]
            panel_states.append(_PanelState(
                panel_uuid=panel_uuid,
                jury_date=context.dates_by_panel[panel_uuid],
                timing=timing,
                lessons=list(context.lessons_by_panel[panel_uuid]),
                cursor_minute=start_overrides.get(panel_uuid, timing.earliest_start_minute),
            ))

        schedule_entries: list[ScheduleEntry] = []
        unscheduled: list[UnscheduledLesson] = []
        diagnostics: list[OptimizerDiagnostic] = []
        conflicts: list[ConflictExplanation] = []
        bookings: dict[tuple[UUID, date], list[ScheduledLesson]] = {}
        student_bookings: dict[tuple[UUID, date], list[ScheduledLesson]] = {}

        while any(state.lessons for state in panel_states):
            candidates = []
            made_progress = False
            for state in panel_states:
                for fact in tuple(state.lessons):
                    placement = self._find_placement(
                        fact,
                        state,
                        windows_by_person_date,
                        bookings,
                        student_bookings,
                    )
                    if isinstance(placement, _PlacementFailure):
                        unscheduled.append(self._unscheduled(fact, placement.reason))
                        diagnostics.append(OptimizerDiagnostic(
                            code=placement.reason.value,
                            severity=DiagnosticSeverity.WARNING,
                            message=self._reason_message(placement.reason),
                        ))
                        if placement.reason == UnscheduledReasonCode.FIXED_PIANIST_CONFLICT:
                            conflicts.append(ConflictExplanation(
                                code=placement.reason.value,
                                message=self._reason_message(placement.reason),
                                source_lesson_uuids=(fact.source_lesson_uuid, *placement.blocking_lesson_uuids),
                                person_uuid=fact.assigned_pianist.person_uuid if fact.assigned_pianist else None,
                                panel_uuid=state.panel_uuid,
                            ))
                        if placement.reason == UnscheduledReasonCode.STUDENT_CONFLICT:
                            conflicts.append(ConflictExplanation(
                                code=placement.reason.value,
                                message=self._reason_message(placement.reason),
                                source_lesson_uuids=(fact.source_lesson_uuid, *placement.blocking_lesson_uuids),
                                person_uuid=fact.student_person_uuid,
                                panel_uuid=state.panel_uuid,
                            ))
                        state.lessons.remove(fact)
                        made_progress = True
                        continue
                    pianist_uuid = fact.assigned_pianist.person_uuid if fact.assigned_pianist else None
                    # Variant 1 finishes a Pianist's block before opening another Pianist's day.
                    opens_new_pianist_day = int(
                        variant == 1
                        and pianist_uuid is not None
                        and (pianist_uuid, state.jury_date) not in bookings
                    )
                    candidates.append((
                        placement.start_minute,
                        placement.end_minute,
                        opens_new_pianist_day,
                        self._lesson_flexibility(fact, state, windows_by_person_date),
                        state.panel_uuid.hex,
                        fact.source_lesson_uuid.hex,
                        state,
                        fact,
                        placement,
                    ))

            if not candidates:
                if not made_progress:
                    raise RuntimeError("Jury optimizer failed to advance its finite lesson cursor.")
                continue

            _, _, _, _, _, _, state, fact, placement = min(candidates, key=lambda item: item[:6])
            schedule_entries.extend(placement.events_before)
            scheduled = ScheduledLesson(
                panel_uuid=state.panel_uuid,
                jury_date=state.jury_date,
                start_minute=placement.start_minute,
                end_minute=placement.end_minute,
                source_lesson_uuid=fact.source_lesson_uuid,
                student_person_uuid=fact.student_person_uuid,
                pianist_person_uuid=fact.assigned_pianist.person_uuid if fact.assigned_pianist else None,
            )
            schedule_entries.append(scheduled)
            student_bookings.setdefault((scheduled.student_person_uuid, scheduled.jury_date), []).append(scheduled)
            if scheduled.pianist_person_uuid is not None:
                bookings.setdefault((scheduled.pianist_person_uuid, scheduled.jury_date), []).append(scheduled)
            state.cursor_minute = placement.end_minute
            state.juries_since_break = placement.juries_since_break + 1
            state.lessons.remove(fact)

        return _Run(
            schedule_entries=tuple(schedule_entries),
            unscheduled=tuple(unscheduled),
            diagnostics=tuple(diagnostics),
            conflicts=tuple(conflicts),
        )

    @staticmethod
    def _lesson_flexibility(
        fact: FinalizedAccompanistAssignmentFact,
        state: _PanelState,
        windows_by_person_date: dict[tuple[UUID, date], list[JuryAvailabilityWindow]],
    ) -> int:
        pianist = fact.assigned_pianist
        if pianist is None:
            return MINUTES_PER_DAY + 1
        return sum(
            max(0, window.end_minute - max(window.start_minute, state.timing.earliest_start_minute))
            for window in windows_by_person_date.get((pianist.person_uuid, state.jury_date), ())
        )

    def _find_placement(
        self,
        fact: FinalizedAccompanistAssignmentFact,
        state: _PanelState,
        windows_by_person_date: dict[tuple[UUID, date], list[JuryAvailabilityWindow]],
        bookings: dict[tuple[UUID, date], list[ScheduledLesson]],
        student_bookings: dict[tuple[UUID, date], list[ScheduledLesson]],
    ) -> _Placement | _PlacementFailure:
        duration = state.timing.jury_length_minutes
        pianist_uuid = fact.assigned_pianist.person_uuid if fact.assigned_pianist else None
        availability = windows_by_person_date.get((pianist_uuid, state.jury_date), ()) if pianist_uuid else ()
        pianist_bookings = bookings.get((pianist_uuid, state.jury_date), ()) if pianist_uuid else ()
        own_bookings = student_bookings.get((fact.student_person_uuid, state.jury_date), ())
        candidate = state.cursor_minute
        juries_since_break = state.juries_since_break
        events: list[ScheduleEntry] = []
        meal_added = False
        had_pianist_conflict = False
        had_student_conflict = False
        blocking_lessons: set[UUID] = set()
        blocking_student_lessons: set[UUID] = set()
        crossed_day_bound = False

        while candidate + duration <= MINUTES_PER_DAY:
            meal = state.timing.meal_break
            if meal is not None and not meal_added and state.cursor_minute < meal.end_minute and candidate >= meal.end_minute:
                events.append(self._meal_entry(state, meal.start_minute, meal.end_minute))
                meal_added = True
                juries_since_break = 0

            if meal is not None and candidate < meal.end_minute and candidate + duration > meal.start_minute:
                events.append(self._meal_entry(state, meal.start_minute, meal.end_minute))
                meal_added = True
                juries_since_break = 0
                candidate = meal.end_minute
                continue

            periodic = state.timing.periodic_break
            if periodic is not None and juries_since_break >= periodic.every_x_juries:
                break_end = candidate + periodic.length_minutes
                if meal is not None and candidate < meal.end_minute and break_end > meal.start_minute:
                    events.append(self._meal_entry(state, meal.start_minute, meal.end_minute))
                    meal_added = True
                    juries_since_break = 0
                    candidate = meal.end_minute
                    continue
                events.append(BreakEntry(
                    panel_uuid=state.panel_uuid,
                    jury_date=state.jury_date,
                    start_minute=candidate,
                    end_minute=break_end,
                    after_jury_count=periodic.every_x_juries,
                ))
                candidate = break_end
                juries_since_break = 0
                continue

            if pianist_uuid is not None:
                containing_window = next((
                    window for window in availability
                    if window.start_minute <= candidate and candidate + duration <= window.end_minute
                ), None)
                if containing_window is None:
                    next_window = next((window for window in availability if window.start_minute > candidate), None)
                    if next_window is None:
                        crossed_day_bound = candidate + duration > MINUTES_PER_DAY
                        break
                    candidate = next_window.start_minute
                    continue

                overlapping = [
                    booking for booking in pianist_bookings
                    if candidate < booking.end_minute and booking.start_minute < candidate + duration
                ]
                if overlapping:
                    had_pianist_conflict = True
                    blocking_lessons.update(booking.source_lesson_uuid for booking in overlapping)
                    candidate = max(booking.end_minute for booking in overlapping)
                    continue

            student_overlap = [
                booking for booking in own_bookings
                if candidate < booking.end_minute and booking.start_minute < candidate + duration
            ]
            if student_overlap:
                had_student_conflict = True
                blocking_student_lessons.update(booking.source_lesson_uuid for booking in student_overlap)
                candidate = max(booking.end_minute for booking in student_overlap)
                continue

            return _Placement(
                start_minute=candidate,
                end_minute=candidate + duration,
                events_before=tuple(events),
                juries_since_break=juries_since_break,
            )

        if candidate + duration > MINUTES_PER_DAY:
            crossed_day_bound = True
        if had_pianist_conflict:
            reason = UnscheduledReasonCode.FIXED_PIANIST_CONFLICT
        elif had_student_conflict:
            return _PlacementFailure(
                UnscheduledReasonCode.STUDENT_CONFLICT,
                tuple(sorted(blocking_student_lessons, key=lambda item: item.hex)),
            )
        elif pianist_uuid is not None and not any(
            window.end_minute - max(window.start_minute, state.timing.earliest_start_minute) >= duration
            for window in availability
        ):
            reason = UnscheduledReasonCode.AVAILABILITY_TOO_SHORT
        elif crossed_day_bound:
            reason = UnscheduledReasonCode.DAY_BOUND_EXCEEDED
        else:
            reason = UnscheduledReasonCode.NO_FEASIBLE_INTERVAL
        return _PlacementFailure(reason, tuple(sorted(blocking_lessons, key=lambda item: item.hex)))

    @staticmethod
    def _meal_entry(state: _PanelState, start_minute: int, end_minute: int) -> MealBreakEntry:
        return MealBreakEntry(
            panel_uuid=state.panel_uuid,
            jury_date=state.jury_date,
            start_minute=start_minute,
            end_minute=end_minute,
        )

    @staticmethod
    def _unscheduled(
        fact: FinalizedAccompanistAssignmentFact,
        reason: UnscheduledReasonCode,
    ) -> UnscheduledLesson:
        return UnscheduledLesson(
            source_lesson_uuid=fact.source_lesson_uuid,
            reason_code=reason,
            explanation=DeterministicJuryOptimizer._reason_message(reason),
        )

    @staticmethod
    def _reason_message(reason: UnscheduledReasonCode) -> str:
        return {
            UnscheduledReasonCode.NO_FEASIBLE_INTERVAL: "No interval satisfies this Panel's timing and break constraints.",
            UnscheduledReasonCode.FIXED_PIANIST_CONFLICT: "The assigned Pianist is occupied during every remaining legal interval on this Panel date.",
            UnscheduledReasonCode.STUDENT_CONFLICT: "The Student is already scheduled for another Jury during every remaining legal interval on this Panel date.",
            UnscheduledReasonCode.AVAILABILITY_TOO_SHORT: "The assigned Pianist's Jury Availability Windows do not contain an interval long enough for this Jury.",
            UnscheduledReasonCode.DAY_BOUND_EXCEEDED: "No legal interval remains before the end of this Jury day.",
        }[reason]

    @staticmethod
    def _event_order_key(entry: ScheduleEntry) -> tuple[date, int, str, int, str]:
        entry_type_order = 1 if isinstance(entry, ScheduledLesson) else 0
        lesson_key = entry.source_lesson_uuid.hex if isinstance(entry, ScheduledLesson) else ""
        return entry.jury_date, entry.start_minute, entry.panel_uuid.hex, entry_type_order, lesson_key