import { describe, expect, it } from 'vitest'
import {
    EXPERIMENT_ASSIGNMENT_PATH,
    flagOverridesFromAssignments,
    type ExperimentAssignmentResponse,
} from '@/lib/analytics/experiments'

const response = (
    assignments: ExperimentAssignmentResponse['assignments']
): ExperimentAssignmentResponse => ({
    assignments,
    accepted: assignments.length,
    duplicate: 0,
    rejected: 0,
    skipped: 0,
    window: '2026-11-27',
})

describe('experiment assignment boundary', () => {
    it('publishes the first-party path and only allowlisted flag overrides', () => {
        expect(EXPERIMENT_ASSIGNMENT_PATH).toBe('/analytics/experiments/assignment')

        const overrides = flagOverridesFromAssignments(
            response([
                {
                    experiment_key: 'upgrade_cta_copy',
                    variant: 'treatment',
                    variant_label: 'Clear CTA',
                    flag_key: 'upgrade_ctas',
                    flag_override: true,
                    exposure_recorded: true,
                },
                {
                    experiment_key: 'Unknown Experiment',
                    variant: 'treatment',
                    variant_label: 'Unknown',
                    flag_key: 'upgrade_ctas',
                    flag_override: false,
                    exposure_recorded: false,
                },
                {
                    experiment_key: 'billing_test',
                    variant: 'treatment',
                    variant_label: 'Billing',
                    flag_key: 'not_a_real_flag',
                    flag_override: true,
                    exposure_recorded: true,
                },
                {
                    experiment_key: 'boolean_test',
                    variant: 'control',
                    variant_label: 'Control',
                    flag_key: 'billing',
                    flag_override: null,
                    exposure_recorded: true,
                },
            ])
        )

        expect(overrides).toEqual({ upgrade_ctas: true })
    })

    it('drops malformed assignments instead of trusting client-shaped data', () => {
        expect(flagOverridesFromAssignments(null)).toEqual({})
        expect(flagOverridesFromAssignments({} as ExperimentAssignmentResponse)).toEqual({})
        expect(
            flagOverridesFromAssignments(
                response([
                    {
                        experiment_key: 'Bad Key With Spaces',
                        variant: 'treatment',
                        variant_label: 'Bad',
                        flag_key: 'upgrade_ctas',
                        flag_override: true,
                        exposure_recorded: true,
                    },
                    {
                        experiment_key: 'valid_key',
                        variant: 'treatment',
                        variant_label: 'Valid',
                        flag_key: 'upgrade_ctas',
                        flag_override: 'true' as unknown as boolean,
                        exposure_recorded: true,
                    },
                ])
            )
        ).toEqual({})
    })
})
