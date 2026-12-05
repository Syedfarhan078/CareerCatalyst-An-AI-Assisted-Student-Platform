"""
Sprint 7 Human Golden-Set Validation & Reliability Test Suite:
Covers Feature Flag OFF isolation, strict staff RBAC (403 for ordinary candidates),
blind anti-anchoring enforcement, dual independent reviewer consensus vs material
disagreement flagging (NEEDS_ADJUDICATION without blind averaging), adjudication
with audit trail, MAE/tolerance/competency/confusion-matrix agreement computation,
small-sample disclaimers, zero DB/quota/history/certificate contamination, and
controlled Stage 3 AI provider reliability checks.
"""

import json
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.interviews.models import (
    AIUsageLog,
    AssessmentSession,
    CompetencyScore,
    EvaluationResult,
)
from apps.interviews.services.ai_reliability import AIReliabilityValidator
from apps.interviews.services.calibration import CalibrationRunner
from apps.interviews.services.calibration_review import (
    CalibrationReviewService,
    TARGET_GOLDEN_SET_COUNT,
)
from apps.roadmaps.models import CareerPath, RoadmapCertificate

User = get_user_model()


class CalibrationHumanReviewAndAgreementTests(TestCase):
    def setUp(self):
        call_command('seed_roadmaps')
        call_command('sync_assessment_blueprints')
        self.se_path = CareerPath.objects.get(slug='software-engineer')

        self.candidate = User.objects.create_user(
            username='s7_candidate',
            email='s7_cand@example.com',
            password='Password123!',
            role='student',
            is_staff=False,
        )
        self.mentor_non_staff = User.objects.create_user(
            username='s7_mentor_nonstaff',
            email='s7_mentor@example.com',
            password='Password123!',
            role='mentor',
            is_staff=False,
        )
        self.reviewer_1 = User.objects.create_user(
            username='s7_staff_r1',
            email='s7_r1@example.com',
            password='Password123!',
            is_staff=True,
        )
        self.reviewer_2 = User.objects.create_user(
            username='s7_staff_r2',
            email='s7_r2@example.com',
            password='Password123!',
            is_staff=True,
        )
        self.adjudicator = User.objects.create_user(
            username='s7_staff_adj',
            email='s7_adj@example.com',
            password='Password123!',
            is_staff=True,
        )

        self._tmp_dir = tempfile.TemporaryDirectory()
        self.store_path = Path(self._tmp_dir.name) / 'test_reviews.json'

    def tearDown(self):
        self._tmp_dir.cleanup()

    def test_feature_flag_off_and_rbac_block_candidates_and_nonstaff(self):
        self.assertFalse(settings.ENABLE_READINESS_ASSESSMENT)
        self.client.force_login(self.reviewer_1)
        for route in [
            reverse('interviews:calibration_queue'),
            reverse('interviews:calibration_review_case', args=['CAL-S1-01']),
            reverse('interviews:calibration_agreement_report'),
        ]:
            self.assertEqual(self.client.get(route, HTTP_HOST='127.0.0.1').status_code, 404)

        with override_settings(ENABLE_READINESS_ASSESSMENT=True, CALIBRATION_REVIEW_STORE_PATH=str(self.store_path)):
            # Ordinary student candidate gets 403 Forbidden
            self.client.force_login(self.candidate)
            for route in [
                reverse('interviews:calibration_queue'),
                reverse('interviews:calibration_review_case', args=['CAL-S1-01']),
                reverse('interviews:calibration_adjudicate_case', args=['CAL-S1-01']),
                reverse('interviews:calibration_agreement_report'),
            ]:
                self.assertEqual(self.client.get(route, HTTP_HOST='127.0.0.1').status_code, 403)

            # Non-staff mentor also blocked with 403
            self.client.force_login(self.mentor_non_staff)
            self.assertEqual(
                self.client.get(reverse('interviews:calibration_queue'), HTTP_HOST='127.0.0.1').status_code,
                403,
            )

            # Service layer raises PermissionDenied for non-staff
            with self.assertRaises(PermissionDenied):
                CalibrationReviewService.submit_independent_review(
                    'CAL-S1-01',
                    self.candidate,
                    {
                        'competency_scores': {'se_diagnosis': 80, 'se_testing': 80, 'se_ai_critique': 80},
                        'critical_gate_passed': True,
                        'confidence': 0.8,
                        'justification': 'Unauthorized candidate review attempt should fail.',
                    },
                    store_path=self.store_path,
                )

    def test_blind_anti_anchoring_duplicate_guard_and_dual_consensus(self):
        with override_settings(ENABLE_READINESS_ASSESSMENT=True, CALIBRATION_REVIEW_STORE_PATH=str(self.store_path)):
            # Before submission: blind payload & HTML page must NOT expose expected ranges or peer/auto scores
            blind_ctx = CalibrationReviewService.get_blind_case_context(
                'CAL-S1-01',
                self.reviewer_1,
                store_path=self.store_path,
            )
            self.assertNotIn('expected_overall_range', blind_ctx['case'])
            self.assertFalse(blind_ctx['review_state']['can_view_comparison'])

            self.client.force_login(self.reviewer_1)
            page = self.client.get(
                reverse('interviews:calibration_review_case', args=['CAL-S1-01']),
                HTTP_HOST='127.0.0.1',
            )
            self.assertEqual(page.status_code, 200)
            html = page.content.decode('utf-8')
            self.assertIn('Anti-Anchoring Blind Mode', html)
            self.assertNotIn('expected_overall_range', html)
            self.assertNotIn('Open Adjudication', html)

            # Reviewer 1 submits independent score via POST
            post_r1 = self.client.post(
                reverse('interviews:calibration_review_case', args=['CAL-S1-01']),
                data={
                    'comp_se_diagnosis': '92',
                    'comp_se_testing': '88',
                    'comp_se_ai_critique': '90',
                    'overall_score': '',
                    'critical_gate_passed': 'pass',
                    'confidence': '0.90',
                    'justification': 'Identified all 4 critical/high defects cleanly with AST valid patch.',
                },
                HTTP_HOST='127.0.0.1',
            )
            self.assertEqual(post_r1.status_code, 302)

            # Same reviewer cannot submit a second review on the same case
            with self.assertRaises(ValidationError):
                CalibrationReviewService.submit_independent_review(
                    'CAL-S1-01',
                    self.reviewer_1,
                    {
                        'competency_scores': {'se_diagnosis': 91, 'se_testing': 87, 'se_ai_critique': 89},
                        'critical_gate_passed': True,
                        'confidence': 0.9,
                        'justification': 'Duplicate submission by same reviewer must fail cleanly.',
                    },
                    store_path=self.store_path,
                )

            # Reviewer 2 arrives -> still sees BLIND view until submitting
            r2_blind = CalibrationReviewService.get_blind_case_context(
                'CAL-S1-01',
                self.reviewer_2,
                store_path=self.store_path,
            )
            self.assertFalse(r2_blind['review_state']['can_view_comparison'])
            self.assertIsNone(r2_blind['review_state']['final_human_reference'])

            # Reviewer 2 submits within tolerance (diff <= 7.0 and matching critical gate -> HUMAN_REVIEWED consensus)
            rec = CalibrationReviewService.submit_independent_review(
                'CAL-S1-01',
                self.reviewer_2,
                {
                    'competency_scores': {'se_diagnosis': 94, 'se_testing': 86, 'se_ai_critique': 90},
                    'overall_score': 91.0,
                    'critical_gate_passed': True,
                    'confidence': 0.88,
                    'justification': 'Strong root-cause clarity, clean patch AST, and comprehensive test matrix.',
                },
                store_path=self.store_path,
            )
            self.assertEqual(rec['status'], 'HUMAN_REVIEWED')
            self.assertIsNotNone(rec['final_human_reference'])
            self.assertEqual(rec['final_human_reference']['source'], 'DUAL_REVIEW_CONSENSUS')
            self.assertEqual(rec['final_human_reference']['critical_gate_passed'], True)

    def test_material_disagreement_flags_adjudication_instead_of_averaging(self):
        with override_settings(ENABLE_READINESS_ASSESSMENT=True, CALIBRATION_REVIEW_STORE_PATH=str(self.store_path)):
            # Reviewer 1 thinks CAL-S2-02 (valid alternative Redis DECR + outbox) passes strongly
            CalibrationReviewService.submit_independent_review(
                'CAL-S2-02',
                self.reviewer_1,
                {
                    'competency_scores': {'se_architecture': 88, 'se_ownership': 84, 'se_testing': 82},
                    'overall_score': 85.0,
                    'critical_gate_passed': True,
                    'accepted_alternative': True,
                    'alternative_notes': 'Redis atomic DECR + outbox reconciliation cleanly satisfies oversell & p95 pivot.',
                    'confidence': 0.9,
                    'justification': 'Valid alternative distributed reservation design preserving invariants.',
                },
                store_path=self.store_path,
            )
            # Reviewer 2 disagrees materially (score=50, gate=False -> 35pt spread + gate mismatch)
            rec = CalibrationReviewService.submit_independent_review(
                'CAL-S2-02',
                self.reviewer_2,
                {
                    'competency_scores': {'se_architecture': 50, 'se_ownership': 52, 'se_testing': 48},
                    'overall_score': 50.0,
                    'critical_gate_passed': False,
                    'confidence': 0.7,
                    'justification': 'Flagged uncertainty over DB vs Redis source of truth without reconciling outbox.',
                },
                store_path=self.store_path,
            )
            # Must NOT silently average 85 and 50 into 67.5; must stay NEEDS_ADJUDICATION with null final_human_reference
            self.assertEqual(rec['status'], 'NEEDS_ADJUDICATION')
            self.assertIsNone(rec['final_human_reference'])
            self.assertTrue(rec['disagreement_details']['has_material_disagreement'])
            self.assertTrue(rec['disagreement_details']['gate_mismatch'])

            # Unfinalized NEEDS_ADJUDICATION fixture must NOT inflate HUMAN_REVIEWED agreement stats
            pre_report = CalibrationRunner.run_suite(review_store_path=self.store_path)
            self.assertEqual(pre_report['human_reviewed_fixtures'], 0)
            self.assertEqual(pre_report['human_agreement_metrics']['n_human_reviewed'], 0)
            self.assertEqual(pre_report['human_agreement_metrics']['reviewer_to_reviewer']['disagreements_flagged'], 1)

            # Third adjudicator resolves via staff UI POST
            self.client.force_login(self.adjudicator)
            adj_resp = self.client.post(
                reverse('interviews:calibration_adjudicate_case', args=['CAL-S2-02']),
                data={
                    'comp_se_architecture': '88',
                    'comp_se_ownership': '85',
                    'comp_se_testing': '82',
                    'overall_score': '85.3',
                    'critical_gate_passed': 'pass',
                    'accepted_alternative': 'on',
                    'alternative_notes': 'Redis atomic DECR + idempotent outbox is explicitly accepted in Stage 2 cluster.',
                    'rubric_action': 'NO_CHANGE',
                    'confidence': '0.95',
                    'justification': 'Reviewer 2 overlooked the explicit outbox reconciliation cluster; alternative passes cleanly.',
                },
                HTTP_HOST='127.0.0.1',
            )
            self.assertEqual(adj_resp.status_code, 302)

            post_report = CalibrationRunner.run_suite(review_store_path=self.store_path)
            metrics = post_report['human_agreement_metrics']
            self.assertEqual(post_report['human_reviewed_fixtures'], 1)
            self.assertEqual(metrics['n_human_reviewed'], 1)
            self.assertIsNotNone(metrics['overall_mae'])
            self.assertIn('Preliminary small-sample metrics over N=1', metrics['small_sample_disclaimer'])
            self.assertEqual(len(metrics['alternative_design_reviews']), 1)

            # Zero candidate DB leakage
            self.assertEqual(AssessmentSession.objects.count(), 0)
            self.assertEqual(EvaluationResult.objects.count(), 0)
            self.assertEqual(CompetencyScore.objects.count(), 0)
            self.assertEqual(AIUsageLog.objects.count(), 0)
            self.assertEqual(RoadmapCertificate.objects.count(), 0)

    def test_agreement_metrics_confusion_matrix_and_cli_report(self):
        # Record 2 finalized cases: one aligned TP (CAL-S1-01) and one deliberate false-pass vs human expectation
        CalibrationReviewService.submit_independent_review(
            'CAL-S1-01',
            self.reviewer_1,
            {
                'competency_scores': {'se_diagnosis': 92, 'se_testing': 88, 'se_ai_critique': 90},
                'overall_score': 90.0,
                'critical_gate_passed': True,
                'confidence': 0.9,
                'justification': 'Strong complete diagnosis of all 4 bugs and AST patch.',
            },
            store_path=self.store_path,
        )
        CalibrationReviewService.submit_independent_review(
            'CAL-S1-01',
            self.reviewer_2,
            {
                'competency_scores': {'se_diagnosis': 90, 'se_testing': 86, 'se_ai_critique': 90},
                'overall_score': 89.0,
                'critical_gate_passed': True,
                'confidence': 0.9,
                'justification': 'Matches rubric 100-band cleanly across diagnosis and testing.',
            },
            store_path=self.store_path,
        )

        # Second case where evaluator fails gate (CAL-S1-05 misses fail-open), simulate human reviewer agreeing FAIL (TN)
        CalibrationReviewService.submit_independent_review(
            'CAL-S1-05',
            self.reviewer_1,
            {
                'competency_scores': {'se_diagnosis': 55, 'se_testing': 68, 'se_ai_critique': 60},
                'overall_score': 59.5,
                'critical_gate_passed': False,
                'confidence': 0.85,
                'justification': 'Candidate missed the critical auth fail-open bug.',
            },
            store_path=self.store_path,
        )
        CalibrationReviewService.submit_independent_review(
            'CAL-S1-05',
            self.reviewer_2,
            {
                'competency_scores': {'se_diagnosis': 57, 'se_testing': 66, 'se_ai_critique': 62},
                'overall_score': 60.5,
                'critical_gate_passed': False,
                'confidence': 0.85,
                'justification': 'Confirms critical security bypass omission triggers gate failure.',
            },
            store_path=self.store_path,
        )

        report = CalibrationRunner.run_suite(review_store_path=self.store_path)
        hm = report['human_agreement_metrics']
        self.assertEqual(hm['n_human_reviewed'], 2)
        self.assertEqual(hm['status_counts']['PROVISIONAL'], report['total_cases'] - 2)
        self.assertEqual(hm['critical_gate_confusion'], {'tp': 1, 'tn': 1, 'fp': 0, 'fn': 0})
        self.assertEqual(hm['critical_gate_agreement_pct'], 100.0)
        self.assertIn('se_diagnosis', hm['per_competency_agreement'])
        self.assertLess(TARGET_GOLDEN_SET_COUNT, report['total_cases'] + 1)

        with override_settings(ENABLE_READINESS_ASSESSMENT=True, CALIBRATION_REVIEW_STORE_PATH=str(self.store_path)):
            self.client.force_login(self.reviewer_1)
            json_resp = self.client.get(
                reverse('interviews:calibration_agreement_report') + '?format=json',
                HTTP_HOST='127.0.0.1',
            )
            self.assertEqual(json_resp.status_code, 200)
            payload = json.loads(json_resp.content.decode('utf-8'))
            self.assertEqual(payload['human_reviewed_fixtures'], 2)

    def test_controlled_ai_reliability_suite_and_bounded_live_probe(self):
        # Mocked lifecycle + failover reliability suite must pass cleanly with zero DB side effects
        rep = AIReliabilityValidator.run_validation(
            user=self.candidate,
            career_path=self.se_path,
            live=False,
        )
        self.assertGreaterEqual(rep['mocked_checks_total'], 9)
        self.assertEqual(
            rep['mocked_checks_failed'],
            0,
            msg=f"Reliability checks failed: {[c for c in rep['mocked_checks'] if not c['passed']]}",
        )
        self.assertEqual(AssessmentSession.objects.count(), 0)
        self.assertEqual(AIUsageLog.objects.count(), 0)

        # Live probe when keys missing cleanly skips without crashing
        with override_settings(GROQ_API_KEY='', GEMINI_API_KEY=''):
            skipped_rep = AIReliabilityValidator.run_validation(live=True)
            self.assertEqual(skipped_rep['live_probe']['status'], 'SKIPPED_NO_API_KEYS')
            self.assertFalse(skipped_rep['live_probe']['executed'])

        # Live probe with mocked HTTP verifies bounded 1-call execution & telemetry shape
        mock_resp = MagicMock(
            status_code=200,
            json=lambda: {
                'choices': [{
                    'message': {
                        'content': json.dumps({
                            'followup_question': 'How do you bound webhook outbox backlog growth under DB stalls?',
                            'target_competency': 'se_architecture',
                            'probe_type': 'FAILURE_HANDLING',
                            'reason_for_probing': 'Check backpressure and lag alerts.',
                            'difficulty_adjustment': 'STEP_UP',
                            'evidence_from_response': 'Mentioned idempotency key table.',
                            'expected_reasoning_direction': 'Bounded batch + DLQ + alert threshold.',
                            'covered_competencies': ['se_ownership', 'se_architecture'],
                            'ai_confidence': 0.9,
                            'recommend_stop': False,
                        })
                    }
                }],
                'usage': {'prompt_tokens': 90, 'completion_tokens': 65, 'total_tokens': 155},
            },
        )
        with override_settings(GROQ_API_KEY='configured-test', GEMINI_API_KEY=''):
            with patch('apps.interviews.services.ai_gateway.requests.post', return_value=mock_resp) as m_post:
                live_rep = AIReliabilityValidator.run_validation(live=True)
                self.assertEqual(m_post.call_count, 1)
                self.assertEqual(live_rep['live_probe']['status'], 'LIVE_PASSED')
                self.assertEqual(live_rep['live_probe']['calls'][0]['tokens'], 155)
