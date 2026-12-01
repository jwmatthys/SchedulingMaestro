from dataclasses import replace
from datetime import timedelta
import unittest

from app.jury_optimizer_contract import (
    BreakEntry,
    JuryScheduleResult,
    MealBreakEntry,
    PeriodicBreakConfiguration,
    ScheduledLesson,
    UnscheduledLesson,
    UnscheduledReasonCode,
)
from app.jury_optimizer import (
    DeterministicJuryOptimizer,
    _Candidate,
    _Context,
    _Run,
    _internal_idle_minutes,
    _room_changes,
    total_pianist_minutes,
)
from tests.fixtures.jury_optimizer_fixtures import (
    make_custom_fixture,
    make_fixture,
    make_stale_accompanist_fixture,
)


class JuryOptimizerDomainContractTests(unittest.TestCase):
    def test_synthetic_scenario_matrix_covers_required_inputs(self):
        scenarios = (
            "single-panel",
            "multiple-panels",
            "multiple-dates",
            "shared-pianist-conflicts",
            "shared-pianist-overbooked",
            "unavailable-pianist",
            "impossible-schedule",
            "meal-breaks",
            "meal-reset",
            "periodic-breaks",
            "day-bound",
            "fill-before-late-window",
            "assigned-optional",
            "preferred-start",
            "duplicate-display-names",
        )
        for scenario in scenarios:
            with self.subTest(scenario=scenario):
                self.assertTrue(make_fixture(scenario).inputs.readiness.approved)

    def test_duplicate_display_names_keep_distinct_uuid_identity(self):
        fixture = make_fixture("duplicate-display-names")
        facts = fixture.inputs.accompanist_assignments

        self.assertEqual(facts[0].student_display_name, facts[1].student_display_name)
        self.assertNotEqual(facts[0].student_person_uuid, facts[1].student_person_uuid)
        self.assertNotEqual(facts[0].source_lesson_uuid, facts[1].source_lesson_uuid)

    def test_stale_accompanist_dependency_is_rejected_before_optimizer_input(self):
        with self.assertRaisesRegex(ValueError, "does not match"):
            make_stale_accompanist_fixture()

    def test_sixty_minute_duration_and_break_configurations_are_valid_contract_inputs(self):
        fixture = make_fixture("periodic-breaks")
        timing = fixture.inputs.panel_timings[0]

        self.assertEqual(timing.jury_length_minutes, 60)
        self.assertEqual(timing.periodic_break.every_x_juries, 2)
        self.assertEqual(timing.periodic_break.length_minutes, 10)
        self.assertEqual(make_fixture("meal-breaks").inputs.panel_timings[0].meal_break.end_minute, 750)

    def test_result_requires_exactly_one_disposition_for_every_required_lesson(self):
        fixture = make_fixture("single-panel")
        lesson_uuid = fixture.lesson_uuids[0]
        fact = fixture.inputs.accompanist_assignments[0]
        panel_uuid = fixture.panel_uuids[0]
        panel_date = fixture.inputs.panel_dates[0].jury_date
        scheduled = ScheduledLesson(
            panel_uuid=panel_uuid,
            jury_date=panel_date,
            start_minute=540,
            end_minute=600,
            source_lesson_uuid=lesson_uuid,
            student_person_uuid=fact.student_person_uuid,
            pianist_person_uuid=None,
        )
        result_fields = dict(
            session_uuid=fixture.inputs.accompanist_result.session_uuid,
            source_result_uuid=fixture.inputs.accompanist_result.result_uuid,
            source_contract_id=fixture.inputs.accompanist_result.contract_id,
            source_contract_version=fixture.inputs.accompanist_result.contract_version,
            source_revision=fixture.inputs.accompanist_result.source_revision,
            jury_input_revision=fixture.inputs.readiness.jury_input_revision,
            required_lesson_uuids=(lesson_uuid,),
        )

        JuryScheduleResult(**result_fields, schedule_entries=(scheduled,), unscheduled_lessons=())
        with self.assertRaisesRegex(ValueError, "Every Jury-required lesson"):
            JuryScheduleResult(**result_fields, schedule_entries=(), unscheduled_lessons=())
        with self.assertRaisesRegex(ValueError, "cannot be both"):
            JuryScheduleResult(
                **result_fields,
                schedule_entries=(scheduled,),
                unscheduled_lessons=(UnscheduledLesson(
                    lesson_uuid,
                    UnscheduledReasonCode.NO_FEASIBLE_INTERVAL,
                    "No legal interval remains.",
                ),),
            )


class JuryOptimizerBehaviorContractTests(unittest.TestCase):
    def setUp(self):
        self.optimizer = DeterministicJuryOptimizer()

    def optimize(self, inputs):
        return self.optimizer.optimize(inputs)

    def test_impossible_schedules_return_explicit_unscheduled_reasons(self):
        fixture = make_fixture("impossible-schedule")
        result = self.optimize(fixture.inputs)
        self.assertEqual({entry.source_lesson_uuid for entry in result.unscheduled_lessons}, set(fixture.lesson_uuids))
        self.assertTrue(all(entry.explanation for entry in result.unscheduled_lessons))
        self.assertTrue(all(entry.reason_code for entry in result.unscheduled_lessons))

    def test_shared_pianist_conflicts_are_never_overlapped(self):
        fixture = make_fixture("shared-pianist-conflicts")
        result = self.optimize(fixture.inputs)
        self.assertFalse(_has_shared_pianist_overlap(result.scheduled_lessons))
        self.assertEqual(len(result.scheduled_lessons), len(fixture.lesson_uuids))

    def test_pianist_overcapacity_returns_explicit_conflict_without_substitution(self):
        fixture = make_fixture("shared-pianist-overbooked")
        result = self.optimize(fixture.inputs)

        self.assertEqual(len(result.scheduled_lessons), 1)
        self.assertEqual(len(result.unscheduled_lessons), 1)
        self.assertEqual(result.unscheduled_lessons[0].reason_code, UnscheduledReasonCode.FIXED_PIANIST_CONFLICT)
        self.assertEqual(len(result.conflict_explanations), 1)
        self.assertEqual(result.conflict_explanations[0].person_uuid, fixture.pianist_uuids[0])

    def test_same_student_is_never_scheduled_in_two_places_at_once(self):
        fixture = make_fixture("multiple-panels")
        student_uuid = fixture.inputs.accompanist_assignments[0].student_person_uuid
        inputs = replace(
            fixture.inputs,
            accompanist_assignments=tuple(
                replace(fact, student_person_uuid=student_uuid, pianist_required=False, assigned_pianist=None)
                for fact in fixture.inputs.accompanist_assignments
            ),
            jury_lesson_entries=tuple(
                replace(entry, student_person_uuid=student_uuid) for entry in fixture.inputs.jury_lesson_entries
            ),
        )
        result = self.optimize(inputs)

        self.assertEqual(len(result.scheduled_lessons), 2)
        first, second = sorted(result.scheduled_lessons, key=lambda entry: entry.start_minute)
        self.assertFalse(_overlaps(first.start_minute, first.end_minute, second.start_minute, second.end_minute))

    def test_panel_assignment_and_date_are_authoritative(self):
        fixture = make_fixture("multiple-panels")
        result = self.optimize(fixture.inputs)
        expected = {entry.source_lesson_uuid: entry.panel_uuid for entry in fixture.inputs.jury_lesson_entries}
        expected_dates = {item.panel_uuid: item.jury_date for item in fixture.inputs.panel_dates}
        self.assertTrue(all(entry.panel_uuid == expected[entry.source_lesson_uuid] for entry in result.scheduled_lessons))
        self.assertTrue(all(entry.jury_date == expected_dates[entry.panel_uuid] for entry in result.scheduled_lessons))

    def test_finalized_pianist_assignments_are_never_substituted(self):
        fixture = make_fixture("shared-pianist-conflicts")
        result = self.optimize(fixture.inputs)
        expected = {
            fact.source_lesson_uuid: fact.assigned_pianist.person_uuid
            for fact in fixture.inputs.accompanist_assignments
        }
        self.assertTrue(all(
            entry.pianist_person_uuid == expected[entry.source_lesson_uuid]
            for entry in result.scheduled_lessons
        ))

    def test_availability_windows_are_hard_constraints(self):
        fixture = make_fixture("unavailable-pianist")
        result = self.optimize(fixture.inputs)
        self.assertFalse(_outside_availability(result.scheduled_lessons, fixture.inputs.pianist_availability_windows))

    def test_identical_inputs_produce_identical_results(self):
        fixture = make_fixture("preferred-start")
        self.assertEqual(self.optimize(fixture.inputs), self.optimize(fixture.inputs))

    def test_result_is_independent_of_dto_collection_order(self):
        fixture = make_fixture("multiple-panels")
        reversed_inputs = replace(
            fixture.inputs,
            accompanist_assignments=tuple(reversed(fixture.inputs.accompanist_assignments)),
            jury_lesson_entries=tuple(reversed(fixture.inputs.jury_lesson_entries)),
            panel_dates=tuple(reversed(fixture.inputs.panel_dates)),
            panel_timings=tuple(reversed(fixture.inputs.panel_timings)),
            pianist_availability_windows=tuple(reversed(fixture.inputs.pianist_availability_windows)),
        )

        self.assertEqual(self.optimize(fixture.inputs), self.optimize(reversed_inputs))

    def test_duration_day_bounds_and_configured_breaks_are_respected(self):
        for scenario in ("meal-breaks", "periodic-breaks"):
            with self.subTest(scenario=scenario):
                fixture = make_fixture(scenario)
                result = self.optimize(fixture.inputs)
                timing_by_panel = {item.panel_uuid: item for item in fixture.inputs.panel_timings}
                for entry in result.scheduled_lessons:
                    self.assertEqual(
                        entry.end_minute - entry.start_minute,
                        timing_by_panel[entry.panel_uuid].jury_length_minutes,
                    )
                    self.assertLessEqual(entry.end_minute, 24 * 60)
                breaks = result.meal_break_entries + result.periodic_break_entries
                self.assertTrue(all(
                    not _overlaps(entry.start_minute, entry.end_minute, break_entry.start_minute, break_entry.end_minute)
                    for entry in result.scheduled_lessons
                    for break_entry in breaks
                    if entry.panel_uuid == break_entry.panel_uuid and entry.jury_date == break_entry.jury_date
                ))

    def test_every_required_lesson_receives_one_complete_outcome(self):
        fixture = make_fixture("single-panel")
        result = self.optimize(fixture.inputs)
        outcomes = [entry.source_lesson_uuid for entry in result.scheduled_lessons]
        outcomes.extend(entry.source_lesson_uuid for entry in result.unscheduled_lessons)
        self.assertCountEqual(outcomes, fixture.lesson_uuids)
        self.assertEqual(len(outcomes), len(set(outcomes)))
        self.assertEqual(result.session_uuid, fixture.inputs.accompanist_result.session_uuid)
        self.assertEqual(result.source_result_uuid, fixture.inputs.accompanist_result.result_uuid)
        self.assertEqual(result.source_revision, fixture.inputs.accompanist_result.source_revision)
        self.assertEqual(result.source_contract_version, 2)
        self.assertEqual(result.jury_input_revision, fixture.inputs.readiness.jury_input_revision)

    def test_multiple_dates_allow_same_pianist_at_same_time(self):
        fixture = make_fixture("multiple-dates")
        result = self.optimize(fixture.inputs)

        self.assertEqual(len(result.scheduled_lessons), 2)
        self.assertEqual({entry.jury_date for entry in result.scheduled_lessons}, {item.jury_date for item in fixture.inputs.panel_dates})
        self.assertEqual({entry.start_minute for entry in result.scheduled_lessons}, {540})

    def test_unavailable_fixed_pianist_is_not_replaced(self):
        fixture = make_fixture("unavailable-pianist")
        result = self.optimize(fixture.inputs)

        self.assertEqual(len(result.scheduled_lessons), 0)
        self.assertEqual(len(result.unscheduled_lessons), 1)
        self.assertEqual(result.unscheduled_lessons[0].reason_code, UnscheduledReasonCode.AVAILABILITY_TOO_SHORT)

    def test_day_bound_is_enforced(self):
        fixture = make_fixture("day-bound")
        result = self.optimize(fixture.inputs)

        self.assertEqual(len(result.scheduled_lessons), 1)
        self.assertEqual(result.scheduled_lessons[0].end_minute, 1440)
        self.assertEqual(result.unscheduled_lessons[0].reason_code, UnscheduledReasonCode.DAY_BOUND_EXCEEDED)

    def test_periodic_breaks_follow_configured_jury_count_and_length(self):
        fixture = make_fixture("periodic-breaks")
        result = self.optimize(fixture.inputs)

        self.assertEqual(len(result.periodic_break_entries), 2)
        self.assertEqual([(entry.start_minute, entry.end_minute) for entry in result.periodic_break_entries], [(660, 670), (790, 800)])
        self.assertTrue(all(isinstance(entry, BreakEntry) for entry in result.periodic_break_entries))

    def test_meal_break_resets_periodic_break_counter(self):
        fixture = make_fixture("meal-reset")
        result = self.optimize(fixture.inputs)

        self.assertEqual([(entry.start_minute, entry.end_minute) for entry in result.meal_break_entries], [(660, 690)])
        self.assertEqual([(entry.start_minute, entry.end_minute) for entry in result.periodic_break_entries], [(750, 760)])
        self.assertTrue(all(isinstance(entry, MealBreakEntry) for entry in result.meal_break_entries))

    def test_single_panel_schedules_earliest_and_multi_panel_demand_is_serialized_by_pianist(self):
        single = self.optimize(make_fixture("single-panel").inputs)
        multiple = self.optimize(make_fixture("multiple-panels").inputs)

        self.assertEqual(single.scheduled_lessons[0].start_minute, 540)
        self.assertEqual(len(multiple.scheduled_lessons), 2)
        self.assertFalse(_has_shared_pianist_overlap(multiple.scheduled_lessons))

    def test_flexible_lesson_fills_early_time_before_a_late_fixed_pianist_window(self):
        fixture = make_fixture("fill-before-late-window")
        result = self.optimize(fixture.inputs)

        self.assertEqual(len(result.scheduled_lessons), 2)
        panel_zero_lessons = [entry for entry in result.scheduled_lessons if entry.panel_uuid == fixture.panel_uuids[0]]
        self.assertEqual(sorted(entry.start_minute for entry in panel_zero_lessons), [540, 600])

    def test_assigned_pianist_is_retained_even_when_pianist_is_not_required(self):
        fixture = make_fixture("assigned-optional")
        result = self.optimize(fixture.inputs)

        self.assertFalse(fixture.inputs.accompanist_assignments[0].pianist_required)
        self.assertEqual(result.scheduled_lessons[0].pianist_person_uuid, fixture.pianist_uuids[0])


class JuryOptimizerPianistHoursObjectiveTests(unittest.TestCase):
    """Objective order: placed count, Pianist cost, Panel idle, room changes, stable tie-break."""

    def setUp(self):
        self.optimizer = DeterministicJuryOptimizer()

    def _delayed_start_fixture(self, panel_a_preferred=630):
        # Q is only available 11:00-12:00, so Panel A cannot finish before 11:30; P also has a Panel B jury at 11:00.
        return make_custom_fixture(
            "delayed-start",
            panels=[
                {"earliest": 540, "preferred": panel_a_preferred, "length": 30},
                {"earliest": 660, "preferred": 660, "length": 30},
            ],
            lessons=[(0, 0), (0, 1), (1, 0)],
            availability={0: [(540, 1020)], 1: [(660, 720)]},
        )

    def _assert_one_disposition(self, fixture, result):
        outcomes = [entry.source_lesson_uuid for entry in result.scheduled_lessons]
        outcomes.extend(entry.source_lesson_uuid for entry in result.unscheduled_lessons)
        self.assertCountEqual(outcomes, fixture.lesson_uuids)

    def test_total_pianist_minutes_is_first_start_to_last_end_per_pianist_and_date(self):
        fixture = make_custom_fixture(
            "hours-definition",
            panels=[{"earliest": 540, "length": 10}],
            lessons=[(0, 0), (0, 0), (0, 1)],
            availability={0: [(540, 1020)], 1: [(540, 1020)]},
        )
        lessons = [
            ScheduledLesson(
                panel_uuid=fixture.panel_uuids[0], jury_date=fixture.inputs.panel_dates[0].jury_date,
                start_minute=start, end_minute=start + 10, source_lesson_uuid=fixture.lesson_uuids[0],
                student_person_uuid=fixture.lesson_uuids[0], pianist_person_uuid=fixture.pianist_uuids[pianist],
            )
            for start, pianist in ((540, 0), (720, 0), (540, 1))
        ]
        self.assertEqual(total_pianist_minutes(lessons), 190 + 10)

    def test_compact_pianist_blocks_beat_interleaved_order(self):
        fixture = make_custom_fixture(
            "compact-blocks",
            panels=[{"earliest": 540, "length": 10}],
            lessons=[(0, 0), (0, 1), (0, 0), (0, 1)],
            availability={0: [(540, 1020)], 1: [(540, 1020)]},
        )
        result = self.optimizer.optimize(fixture.inputs)

        self.assertEqual(len(result.scheduled_lessons), 4)
        self.assertEqual(total_pianist_minutes(result.scheduled_lessons), 40)
        self._assert_one_disposition(fixture, result)

    def test_scattered_pianist_span_loses_to_compact_span_across_panels(self):
        fixture = self._delayed_start_fixture()
        result = self.optimizer.optimize(fixture.inputs)

        self.assertEqual(len(result.scheduled_lessons), 3)
        pianist_zero = sorted(
            entry.start_minute for entry in result.scheduled_lessons if entry.pianist_person_uuid == fixture.pianist_uuids[0]
        )
        self.assertEqual(pianist_zero, [630, 660])
        self.assertEqual(total_pianist_minutes(result.scheduled_lessons), 60 + 30)
        self._assert_one_disposition(fixture, result)

    def test_panel_start_is_delayed_for_pianist_hours_but_never_before_earliest_start(self):
        fixture = self._delayed_start_fixture()
        result = self.optimizer.optimize(fixture.inputs)
        earliest = {item.panel_uuid: item.earliest_start_minute for item in fixture.inputs.panel_timings}

        self.assertTrue(all(entry.start_minute >= earliest[entry.panel_uuid] for entry in result.scheduled_lessons))
        panel_a = [entry for entry in result.scheduled_lessons if entry.panel_uuid == fixture.panel_uuids[0]]
        self.assertEqual(min(entry.start_minute for entry in panel_a), 630)

    def _shared_pianist_panels(self, shared_pianists):
        # Panel A (Preferred 9:00) and Panel B (11:00) share pianists, so delaying A shortens each shared span.
        lessons = [(0, index) for index in range(shared_pianists)] + [(1, index) for index in range(shared_pianists)]
        return make_custom_fixture(
            f"shared-{shared_pianists}",
            panels=[
                {"earliest": 540, "preferred": 540, "length": 10},
                {"earliest": 660, "preferred": 660, "length": 10},
            ],
            lessons=lessons,
            availability={index: [(480, 1020)] for index in range(shared_pianists)},
        )

    def test_large_pianist_savings_justify_moving_a_panel_from_its_preferred_start(self):
        fixture = self._shared_pianist_panels(7)
        result = self.optimizer.optimize(fixture.inputs)
        panel_a = [entry for entry in result.scheduled_lessons if entry.panel_uuid == fixture.panel_uuids[0]]

        self.assertGreater(min(entry.start_minute for entry in panel_a), 540)
        self.assertLess(total_pianist_minutes(result.scheduled_lessons), 7 * 130)

    def test_preferred_start_deviation_costs_six_minutes_per_minute_of_pianist_time(self):
        # Each deviation minute costs 6 Pianist minutes, so five shared pianists do not justify moving Panel A.
        fixture = self._shared_pianist_panels(5)
        result = self.optimizer.optimize(fixture.inputs)
        panel_a = [entry for entry in result.scheduled_lessons if entry.panel_uuid == fixture.panel_uuids[0]]

        self.assertEqual(min(entry.start_minute for entry in panel_a), 540)

    def test_preferred_start_breaks_ties_when_pianist_hours_are_equal(self):
        fixture = make_custom_fixture(
            "preferred-tie",
            panels=[{"earliest": 540, "preferred": 600, "length": 30}],
            lessons=[(0, None), (0, None)],
            availability={},
        )
        result = self.optimizer.optimize(fixture.inputs)

        self.assertEqual(min(entry.start_minute for entry in result.scheduled_lessons), 600)

    def test_maximum_placement_count_outranks_lower_pianist_hours(self):
        fixture = make_custom_fixture(
            "count-first",
            panels=[{"earliest": 540, "length": 30}],
            lessons=[(0, 0), (0, 0)],
            availability={0: [(540, 600)]},
        )
        result = self.optimizer.optimize(fixture.inputs)

        self.assertEqual(len(result.scheduled_lessons), 2)
        self.assertEqual(total_pianist_minutes(result.scheduled_lessons), 60)

    def test_hard_constraints_dominate_the_objective(self):
        fixture = make_custom_fixture(
            "hard-constraints",
            panels=[
                {"earliest": 540, "preferred": 540, "length": 30, "meal": (600, 630), "periodic": (2, 10)},
                {"earliest": 540, "preferred": 540, "length": 30},
            ],
            lessons=[(0, 0), (0, 0), (0, 0), (1, 0), (1, 1)],
            availability={0: [(540, 780)], 1: [(570, 630)]},
        )
        result = self.optimizer.optimize(fixture.inputs)

        self.assertFalse(_has_shared_pianist_overlap(result.scheduled_lessons))
        self.assertFalse(_outside_availability(result.scheduled_lessons, fixture.inputs.pianist_availability_windows))
        for jury in result.scheduled_lessons:
            for entry in result.meal_break_entries + result.periodic_break_entries:
                if entry.panel_uuid == jury.panel_uuid:
                    self.assertFalse(_overlaps(jury.start_minute, jury.end_minute, entry.start_minute, entry.end_minute))
        self.assertEqual([(e.start_minute, e.end_minute) for e in result.meal_break_entries], [(600, 630)])
        self._assert_one_disposition(fixture, result)

    def test_results_are_deterministic_and_independent_of_input_order(self):
        for fixture in (self._delayed_start_fixture(), make_fixture("multiple-panels")):
            reordered = replace(
                fixture.inputs,
                accompanist_assignments=tuple(reversed(fixture.inputs.accompanist_assignments)),
                jury_lesson_entries=tuple(reversed(fixture.inputs.jury_lesson_entries)),
                panel_dates=tuple(reversed(fixture.inputs.panel_dates)),
                panel_timings=tuple(reversed(fixture.inputs.panel_timings)),
                pianist_availability_windows=tuple(reversed(fixture.inputs.pianist_availability_windows)),
            )
            first = self.optimizer.optimize(fixture.inputs)
            self.assertEqual(first, self.optimizer.optimize(fixture.inputs))
            self.assertEqual(first, self.optimizer.optimize(reordered))

    def test_unscheduled_lessons_keep_exactly_one_disposition(self):
        fixture = make_custom_fixture(
            "unscheduled",
            panels=[{"earliest": 540, "length": 30}, {"earliest": 540, "length": 30}],
            lessons=[(0, 0), (1, 0), (1, None)],
            availability={0: [(540, 570)]},
        )
        result = self.optimizer.optimize(fixture.inputs)

        self.assertEqual(len(result.unscheduled_lessons), 1)
        self._assert_one_disposition(fixture, result)


class JuryOptimizerRoomChangeTests(unittest.TestCase):
    def setUp(self):
        self.optimizer = DeterministicJuryOptimizer()
        self.fixture = make_custom_fixture(
            "room-demo",
            panels=[
                {"earliest": 600, "length": 12, "room": "Hall"},
                {"earliest": 600, "length": 12, "room": "G04"},
            ],
            lessons=[(0, 0), (0, 0), (0, 1), (0, 0), (1, None), (1, None), (1, 0), (1, 0)],
            availability={0: [(600, 660)], 1: [(600, 660)]},
        )

    def _changes(self, entries, inputs):
        context = _Context(
            timings_by_panel={timing.panel_uuid: timing for timing in inputs.panel_timings},
            dates_by_panel={},
            lessons_by_panel={},
            windows_by_person_date={},
        )
        return _room_changes(context, entries)

    def test_rearrangement_reduces_changes_without_worsening_existing_objectives(self):
        inputs = self.fixture.inputs
        no_rooms = replace(inputs, panel_timings=tuple(replace(timing, room="") for timing in inputs.panel_timings))
        original = self.optimizer.optimize(no_rooms)
        improved = self.optimizer.optimize(inputs)

        self.assertEqual(self._changes(original.scheduled_lessons, inputs), 3)
        self.assertEqual(self._changes(improved.scheduled_lessons, inputs), 1)
        self.assertEqual(len(original.scheduled_lessons), len(improved.scheduled_lessons))
        self.assertEqual(total_pianist_minutes(original.scheduled_lessons), total_pianist_minutes(improved.scheduled_lessons))
        self.assertEqual(_internal_idle_minutes(original.schedule_entries), _internal_idle_minutes(improved.schedule_entries))
        for panel_uuid in self.fixture.panel_uuids:
            self.assertEqual(
                min(entry.start_minute for entry in original.scheduled_lessons if entry.panel_uuid == panel_uuid),
                min(entry.start_minute for entry in improved.scheduled_lessons if entry.panel_uuid == panel_uuid),
            )
        self.assertFalse(_has_shared_pianist_overlap(improved.scheduled_lessons))
        self.assertFalse(_outside_availability(improved.scheduled_lessons, inputs.pianist_availability_windows))
        reordered = replace(
            inputs,
            accompanist_assignments=tuple(reversed(inputs.accompanist_assignments)),
            jury_lesson_entries=tuple(reversed(inputs.jury_lesson_entries)),
            panel_timings=tuple(reversed(inputs.panel_timings)),
        )
        self.assertEqual(improved, self.optimizer.optimize(reordered))

    def test_unavailable_swap_is_not_used(self):
        inputs = self.fixture.inputs
        windows = tuple(
            replace(window, end_minute=636) if window.pianist_person_uuid == self.fixture.pianist_uuids[1] else window
            for window in inputs.pianist_availability_windows
        )
        inputs = replace(inputs, pianist_availability_windows=windows)
        result = self.optimizer.optimize(inputs)
        self.assertFalse(_outside_availability(result.scheduled_lessons, windows))
        self.assertFalse(_has_shared_pianist_overlap(result.scheduled_lessons))

    def test_room_changes_do_not_outrank_pianist_cost(self):
        inputs = self.fixture.inputs
        extended_windows = tuple(
            replace(window, end_minute=672) if window.pianist_person_uuid == self.fixture.pianist_uuids[0] else window
            for window in inputs.pianist_availability_windows
        )
        no_rooms = replace(inputs, panel_timings=tuple(replace(timing, room="") for timing in inputs.panel_timings))
        original = self.optimizer.optimize(no_rooms)
        improved = self.optimizer.optimize(inputs)
        last = max(
            (entry for entry in improved.scheduled_lessons if entry.pianist_person_uuid == self.fixture.pianist_uuids[0]),
            key=lambda entry: entry.start_minute,
        )
        delayed = tuple(
            replace(entry, start_minute=entry.start_minute + 12, end_minute=entry.end_minute + 12)
            if entry is last else entry
            for entry in improved.schedule_entries
        )
        context = _Context(
            timings_by_panel={timing.panel_uuid: timing for timing in inputs.panel_timings},
            dates_by_panel={},
            lessons_by_panel={},
            windows_by_person_date={},
        )
        original_score = self.optimizer._score(context, _Run(original.schedule_entries, (), (), ()))
        delayed_score = self.optimizer._score(context, _Run(delayed, (), (), ()))
        self.assertFalse(_outside_availability(delayed, extended_windows))
        self.assertLess(delayed_score[3], original_score[3])
        self.assertGreater(delayed_score[1], original_score[1])
        self.assertLess(original_score, delayed_score)

    def test_same_or_unknown_rooms_do_not_create_room_changes(self):
        inputs = self.fixture.inputs
        same_room = replace(inputs, panel_timings=tuple(
            replace(timing, room=room) for timing, room in zip(inputs.panel_timings, ("  HALL ", "hall"))
        ))
        blank_room = replace(inputs, panel_timings=tuple(replace(timing, room="") for timing in inputs.panel_timings))
        same_result = self.optimizer.optimize(same_room)
        self.assertEqual(self._changes(same_result.scheduled_lessons, same_room), 0)
        self.assertEqual(same_result, self.optimizer.optimize(blank_room))
        unknown = replace(inputs, panel_timings=(
            inputs.panel_timings[0], replace(inputs.panel_timings[1], room=" "),
        ))
        self.assertEqual(self._changes(same_result.scheduled_lessons, unknown), 0)

    def test_unknown_room_breaks_comparison_and_dates_are_independent(self):
        fixture = make_custom_fixture(
            "unknown-rooms",
            panels=[
                {"earliest": 600, "length": 10, "room": "Hall"},
                {"earliest": 600, "length": 10, "room": ""},
                {"earliest": 600, "length": 10, "room": "G04"},
            ],
            lessons=[(0, 0), (1, 0), (2, 0)],
            availability={0: [(600, 660)]},
        )
        entries = tuple(
            ScheduledLesson(
                panel_uuid=fixture.panel_uuids[index],
                jury_date=fixture.inputs.panel_dates[index].jury_date,
                start_minute=600 + 10 * index,
                end_minute=610 + 10 * index,
                source_lesson_uuid=fixture.lesson_uuids[index],
                student_person_uuid=fixture.inputs.accompanist_assignments[index].student_person_uuid,
                pianist_person_uuid=fixture.pianist_uuids[0],
            )
            for index in range(3)
        )
        self.assertEqual(self._changes(entries, fixture.inputs), 0)
        self.assertEqual(self._changes((entries[0], entries[2]), fixture.inputs), 1)
        next_day = replace(entries[2], jury_date=entries[2].jury_date + timedelta(days=1))
        self.assertEqual(self._changes((entries[0], next_day), fixture.inputs), 0)

    def test_breaks_and_student_bookings_remain_hard_constraints(self):
        inputs = self.fixture.inputs
        timing = replace(inputs.panel_timings[0], periodic_break=PeriodicBreakConfiguration(2, 12))
        student = inputs.accompanist_assignments[0].student_person_uuid
        facts = tuple(
            replace(fact, student_person_uuid=student) if index == 6 else fact
            for index, fact in enumerate(inputs.accompanist_assignments)
        )
        entries = tuple(
            replace(entry, student_person_uuid=student) if index == 6 else entry
            for index, entry in enumerate(inputs.jury_lesson_entries)
        )
        inputs = replace(
            inputs,
            panel_timings=(timing, inputs.panel_timings[1]),
            accompanist_assignments=facts,
            jury_lesson_entries=entries,
        )
        result = self.optimizer.optimize(inputs)
        self.assertFalse(_has_shared_pianist_overlap(result.scheduled_lessons))
        self.assertFalse(_outside_availability(result.scheduled_lessons, inputs.pianist_availability_windows))
        same_student = sorted(
            (entry for entry in result.scheduled_lessons if entry.student_person_uuid == student),
            key=lambda entry: entry.start_minute,
        )
        self.assertEqual(len(same_student), 2)
        self.assertLessEqual(same_student[0].end_minute, same_student[1].start_minute)
        panel_events = sorted(
            (entry for entry in result.schedule_entries if entry.panel_uuid == timing.panel_uuid),
            key=lambda entry: entry.start_minute,
        )
        count = 0
        for event in panel_events:
            if isinstance(event, BreakEntry):
                self.assertEqual(count, 2)
                count = 0
            else:
                self.assertLess(count, 2)
                count += 1

    def test_search_repairs_more_than_three_independent_room_switch_patterns(self):
        panels = [
            {"earliest": 600, "length": 12, "room": "A" if index % 2 == 0 else "B"}
            for index in range(8)
        ]
        lessons = []
        for index in range(4):
            panel, pianist = 2 * index, 2 * index
            lessons.extend([
                (panel, pianist), (panel, pianist), (panel, pianist + 1), (panel, pianist),
                (panel + 1, None), (panel + 1, None), (panel + 1, pianist), (panel + 1, pianist),
            ])
        fixture = make_custom_fixture(
            "independent-room-switches",
            panels=panels,
            lessons=lessons,
            availability={index: [(600, 660)] for index in range(8)},
        )
        inputs = fixture.inputs
        windows = {}
        for window in inputs.pianist_availability_windows:
            windows.setdefault((window.pianist_person_uuid, window.jury_date), []).append(window)
        context = _Context(
            timings_by_panel={timing.panel_uuid: timing for timing in inputs.panel_timings},
            dates_by_panel={panel.panel_uuid: panel.jury_date for panel in inputs.panel_dates},
            lessons_by_panel={},
            windows_by_person_date=windows,
        )
        starts = (600, 612, 624, 636, 600, 612, 624, 648)
        entries = tuple(
            ScheduledLesson(
                panel_uuid=entry.panel_uuid,
                jury_date=inputs.panel_dates[0].jury_date,
                start_minute=starts[index % 8],
                end_minute=starts[index % 8] + 12,
                source_lesson_uuid=fact.source_lesson_uuid,
                student_person_uuid=fact.student_person_uuid,
                pianist_person_uuid=fact.assigned_pianist.person_uuid if fact.assigned_pianist else None,
            )
            for index, (fact, entry) in enumerate(zip(inputs.accompanist_assignments, inputs.jury_lesson_entries))
        )
        original = _Run(entries, (), (), ())
        original_score = self.optimizer._score(context, original)
        result = self.optimizer._improve_room_changes(context, _Candidate({}, original, original_score))

        self.assertEqual(original_score[3], 12)
        self.assertEqual(result.score[3], 4)
        self.assertEqual(result.score[:3], original_score[:3])
        self.assertFalse(_has_shared_pianist_overlap(result.run.schedule_entries))
        self.assertFalse(_outside_availability(result.run.schedule_entries, inputs.pianist_availability_windows))


def _has_shared_pianist_overlap(entries):
    for index, left in enumerate(entries):
        if left.pianist_person_uuid is None:
            continue
        for right in entries[index + 1:]:
            if left.pianist_person_uuid != right.pianist_person_uuid or left.jury_date != right.jury_date:
                continue
            if left.start_minute < right.end_minute and right.start_minute < left.end_minute:
                return True
    return False


def _outside_availability(entries, windows):
    for entry in entries:
        if entry.pianist_person_uuid is None:
            continue
        if not any(
            window.pianist_person_uuid == entry.pianist_person_uuid
            and window.jury_date == entry.jury_date
            and window.start_minute <= entry.start_minute
            and entry.end_minute <= window.end_minute
            for window in windows
        ):
            return True
    return False


def _overlaps(first_start, first_end, second_start, second_end):
    return first_start < second_end and second_start < first_end