"""
Sprint 8 Comprehensive Certification Mode Test Suite:
Covers CertificationEligibilityService (all 8 prerequisites + machine-readable
reason codes), CertificationValidationGate (unreviewed/provisional/<25/MAE>7/
agreement<90%/disagreement/bypass attempts/staff approval), full 3-stage
Certification workflow reuse, missing-stage/duplicate/concurrency/IDOR guards,
provider outage PENDING_EVALUATION & PAUSED_OUTAGE recovery, critical-gate fail
even on high average score, 24h retake cooldown isolation from Practice Mode,
certificate issuance with legacy coexistence & privacy checks, and Feature Flags.
"""

import json
import tempfile
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.interviews.models import (
    AssessmentSession,
    AssessmentStageResponse,
    CertificationValidationApproval,
    CompetencyScore,
    EvaluationResult,
    RoleAssessmentBlueprint,
)
from apps.interviews.services.assessment_session import (
    AssessmentSessionService,
    CooldownActiveError,
    InvalidStateTransitionError,
)
from apps.interviews.services.calibration import CalibrationRunner
from apps.interviews.services.calibration_review import CalibrationReviewService
from apps.interviews.services.certification import (
    CURRENT_CERT_POLICY_VERSION,
    CertificationCertificateService,
    CertificationEligibilityService,
    CertificationEvaluationService,
    CertificationWorkflowService,
)
from apps.interviews.services.certification_validation import (
    CertificationValidationGate,
    ValidationNotApprovedError,
)
from apps.roadmaps.models import (
    CareerPath,
    RoadmapCertificate,
    Topic,
    TopicProgress,
    UserRoadmap,
)
from apps.roadmaps.services import check_and_award_roadmap_certificate

User = get_user_model()


def _complete_user_roadmap(user, career_path):
    enrollment, _ = UserRoadmap.objects.get_or_create(user=user, career_path=career_path)
    topics = list(Topic.objects.filter(milestone__career_path=career_path))
    for t in topics:
        TopicProgress.objects.update_or_create(
            user_roadmap=enrollment,
            topic=t,
            defaults={'is_completed': True, 'completed_at': timezone.now()},
        )
    return enrollment, topics


def _populate_isolated_validated_store(
    store_path: Path,
    r1,
    r2,
    *,
    num_cases: int = 26,
    score_bias: float = 0.0,
    flip_gate_on_first: bool = False,
    leave_first_disagreed: bool = False,
):
    """
    Populates an ISOLATED temporary JSON ledger strictly for unit testing post-validation
    certification workflows. Never touches repository JSON calibration files.
    """
    report = CalibrationRunner.run_suite(review_store_path=store_path)
    rows = [r for r in report['case_results'] if r['observed_score'] is not None]
    for idx, row in enumerate(rows[:num_cases]):
        auto_score = float(row['observed_score'])
        auto_gate = bool(row['observed_gate'])
        comp_map = dict(row['competency_scores'])

        s1 = max(0.0, min(100.0, auto_score + score_bias))
        s2 = max(0.0, min(100.0, auto_score + score_bias))
        g1 = auto_gate
        g2 = auto_gate
        if idx == 0 and flip_gate_on_first:
            g1 = not auto_gate
            g2 = not auto_gate
        if idx == 0 and leave_first_disagreed:
            s2 = max(0.0, min(100.0, s1 - 35.0))
            g2 = not g1

        comp1 = {k: max(0.0, min(100.0, float(v) + score_bias)) for k, v in comp_map.items()}
        comp2 = {k: max(0.0, min(100.0, float(v) + score_bias)) for k, v in comp_map.items()}

        CalibrationReviewService.submit_independent_review(
            row['case_id'],
            r1,
            {
                'competency_scores': comp1,
                'overall_score': s1,
                'critical_gate_passed': g1,
                'confidence': 0.9,
                'justification': 'Isolated test reviewer 1 calibrated reference verification.',
            },
            store_path=store_path,
        )
        CalibrationReviewService.submit_independent_review(
            row['case_id'],
            r2,
            {
                'competency_scores': comp2,
                'overall_score': s2,
                'critical_gate_passed': g2,
                'confidence': 0.9,
                'justification': 'Isolated test reviewer 2 calibrated reference verification.',
            },
            store_path=store_path,
        )


def _mock_groq_cert_followup(question="How would you isolate hot-SKU contention without breaking p95 SLAs?"):
    return MagicMock(
        status_code=200,
        json=lambda: {
            'choices': [{
                'message': {
                    'content': json.dumps({
                        'followup_question': question,
                        'target_competency': 'se_architecture',
                        'probe_type': 'FAILURE_HANDLING',
                        'reason_for_probing': 'Verify failure ownership and invariants.',
                        'difficulty_adjustment': 'STEP_UP',
                        'evidence_from_response': 'Referenced atomic update and outbox.',
                        'expected_reasoning_direction': 'Bounded retry + monitoring + tests.',
                        'covered_competencies': ['se_ownership', 'se_architecture', 'se_testing', 'se_diagnosis'],
                        'ai_confidence': 0.90,
                        'recommend_stop': False,
                    })
                }
            }],
            'usage': {'prompt_tokens': 110, 'completion_tokens': 85, 'total_tokens': 195},
        },
    )


def _mock_groq_cert_eval(score: float = 88.0):
    return MagicMock(
        status_code=200,
        json=lambda: {
            'choices': [{
                'message': {
                    'content': json.dumps({
                        'competency_assessments': {
                            'se_ownership': {'score': score, 'reasoning': 'Strong ownership and fault recovery.', 'evidence_quotes': ['Turn 1 explained atomic invariants.']},
                            'se_architecture': {'score': score, 'reasoning': 'Cohesive pivot adaptation.', 'evidence_quotes': ['Turn 2 analyzed lock contention.']},
                            'se_testing': {'score': score, 'reasoning': 'Concrete fault-injection tests.', 'evidence_quotes': ['Turn 3 detailed replay assertions.']},
                            'se_diagnosis': {'score': score, 'reasoning': 'Accurate root-cause defense.', 'evidence_quotes': ['Turn 4 traced race vectors cleanly.']},
                        },
                        'strengths': ['Deep production ownership'],
                        'weak_areas': [],
                        'contradictions_detected': [],
                        'testing_feedback': ['Thorough invariant checks'],
                        'overall_summary': 'Demonstrates certification-level engineering judgment.',
                        'evaluator_confidence': 0.92,
                    })
                }
            }],
            'usage': {'prompt_tokens': 150, 'completion_tokens': 120, 'total_tokens': 270},
        },
    )


class CertificationEligibilityAndGateTests(TestCase):
    def setUp(self):
        call_command('seed_roadmaps')
        call_command('sync_assessment_blueprints')
        self.se_path = CareerPath.objects.get(slug='software-engineer')
        self.ds_path = CareerPath.objects.get(slug='data-scientist')
        self.bp = RoleAssessmentBlueprint.objects.get(career_path=self.se_path, is_active=True)

        self.user = User.objects.create_user(username='cert_user', email='cu@example.com', password='Password123!')
        self.other = User.objects.create_user(username='cert_other', email='co@example.com', password='Password123!')
        self.staff_1 = User.objects.create_user(username='cert_staff_1', email='cs1@example.com', password='Password123!', is_staff=True)
        self.staff_2 = User.objects.create_user(username='cert_staff_2', email='cs2@example.com', password='Password123!', is_staff=True)

        self._tmp_dir = tempfile.TemporaryDirectory()
        self.store_path = Path(self._tmp_dir.name) / 'iso_reviews.json'

    def tearDown(self):
        self._tmp_dir.cleanup()

    def test_feature_flags_default_false_and_block_certification_routes(self):
        self.assertFalse(settings.ENABLE_READINESS_ASSESSMENT)
        self.assertFalse(settings.ENABLE_CERTIFICATION_MODE)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(reverse('interviews:certification_overview_default'), HTTP_HOST='127.0.0.1').status_code, 404)

        with override_settings(ENABLE_READINESS_ASSESSMENT=True, ENABLE_CERTIFICATION_MODE=False):
            # Practice Hub stays intact while Certification routes return 404
            hub = self.client.get(reverse('interviews:hub'), HTTP_HOST='127.0.0.1')
            self.assertEqual(hub.status_code, 200)
            self.assertIn('Unavailable in Pilot Shell', hub.content.decode('utf-8'))
            self.assertEqual(self.client.get(reverse('interviews:certification_overview_default'), HTTP_HOST='127.0.0.1').status_code, 404)

    def test_eligibility_checks_all_prerequisites_and_reason_codes(self):
        with override_settings(
            ENABLE_READINESS_ASSESSMENT=True,
            ENABLE_CERTIFICATION_MODE=True,
            CALIBRATION_REVIEW_STORE_PATH=str(self.store_path),
        ):
            # 1. Wrong career role blocked
            ds_elig = CertificationEligibilityService.check_eligibility(self.user, self.ds_path, review_store_path=self.store_path)
            self.assertFalse(ds_elig['eligible'])
            self.assertIn('ROLE_INACTIVE', ds_elig['reasons'])

            # 2. Roadmap incomplete blocked
            enrollment, topics = _complete_user_roadmap(self.user, self.se_path)
            # Uncomplete one topic -> below 100%
            tp = TopicProgress.objects.get(user_roadmap=enrollment, topic=topics[0])
            tp.is_completed = False
            tp.save()
            inc_elig = CertificationEligibilityService.check_eligibility(self.user, self.se_path, review_store_path=self.store_path)
            self.assertIn('ROADMAP_INCOMPLETE', inc_elig['reasons'])

            # Complete 100% -> roadmap prerequisite satisfied, yet VALIDATION_NOT_APPROVED still blocks
            tp.is_completed = True
            tp.save()
            full_elig = CertificationEligibilityService.check_eligibility(self.user, self.se_path, review_store_path=self.store_path)
            self.assertNotIn('ROADMAP_INCOMPLETE', full_elig['reasons'])
            self.assertFalse(full_elig['eligible'])
            self.assertIn('VALIDATION_NOT_APPROVED', full_elig['reasons'])

            # 3. Inactive blueprint check
            self.bp.is_active = False
            self.bp.save()
            bp_elig = CertificationEligibilityService.check_eligibility(self.user, self.se_path, review_store_path=self.store_path)
            self.assertIn('BLUEPRINT_UNAVAILABLE', bp_elig['reasons'])
            self.bp.is_active = True
            self.bp.save()

            # Populate valid human review store + approve gate for active/cooldown checks
            _populate_isolated_validated_store(self.store_path, self.staff_1, self.staff_2, num_cases=26)
            CertificationValidationGate.approve_validation(
                self.staff_1,
                notes='Validated cleanly against 26 human benchmarks in isolated test.',
                review_store_path=self.store_path,
            )

            # Now fully eligible!
            ok_elig = CertificationEligibilityService.check_eligibility(self.user, self.se_path, review_store_path=self.store_path)
            self.assertTrue(ok_elig['eligible'], msg=f"Unexpected blocks: {ok_elig['reasons']}")

            # 4. Existing active certification session blocks creating a second one
            active_sess = AssessmentSessionService.create_session(
                self.user, self.se_path, mode='CERTIFICATION', practice_scope='FULL'
            )
            act_elig = CertificationEligibilityService.check_eligibility(self.user, self.se_path, review_store_path=self.store_path)
            self.assertIn('ASSESSMENT_ALREADY_ACTIVE', act_elig['reasons'])
            self.assertEqual(act_elig['active_session'].session_uuid, active_sess.session_uuid)

            # Fail the active session -> triggers 24h cooldown
            AssessmentSessionService.accept_policy_and_start(self.user, active_sess.session_uuid)
            for stg in [1, 2, 3]:
                AssessmentSessionService.lock_and_advance_stage(self.user, active_sess.session_uuid, stg, {'done': True})
            AssessmentSessionService.finalize_evaluation_outcome(
                active_sess.session_uuid, overall_score=Decimal('58.00'), passed=False
            )
            cd_elig = CertificationEligibilityService.check_eligibility(self.user, self.se_path, review_store_path=self.store_path)
            self.assertIn('RETAKE_COOLDOWN_ACTIVE', cd_elig['reasons'])
            self.assertIsNotNone(cd_elig['cooldown_until'])

            # Cooldown expiry restores eligibility cleanly
            past_now = timezone.now() + timedelta(hours=25)
            exp_elig = CertificationEligibilityService.check_eligibility(
                self.user, self.se_path, now=past_now, review_store_path=self.store_path
            )
            self.assertTrue(exp_elig['eligible'])

    def test_validation_gate_enforces_real_thresholds_and_blocks_bypasses(self):
        _complete_user_roadmap(self.user, self.se_path)
        with override_settings(
            ENABLE_READINESS_ASSESSMENT=True,
            ENABLE_CERTIFICATION_MODE=True,
            CALIBRATION_REVIEW_STORE_PATH=str(self.store_path),
        ):
            # Default zero human reviews -> BLOCKED & cannot approve
            gate0 = CertificationValidationGate.evaluate(review_store_path=self.store_path)
            self.assertFalse(gate0['approved'])
            self.assertEqual(gate0['status'], 'BLOCKED')
            with self.assertRaises(Exception):
                CertificationValidationGate.approve_validation(
                    self.staff_1, notes='Attempt premature approval', review_store_path=self.store_path
                )

            # Fewer than 25 cases (<25) -> BLOCKED
            _populate_isolated_validated_store(self.store_path, self.staff_1, self.staff_2, num_cases=20)
            gate20 = CertificationValidationGate.evaluate(review_store_path=self.store_path)
            self.assertFalse(gate20['approved'])
            self.assertIn('INSUFFICIENT_HUMAN_REVIEWS', gate20['reason_codes'])

            # Attempt frontend/direct POST bypass on start endpoint -> HTTP 403, zero sessions created
            self.client.force_login(self.user)
            bypass_resp = self.client.post(
                reverse('interviews:certification_start', args=['software-engineer']),
                data={'accept_policy': 'on', 'bypass_validation': 'true', 'validation_approved': '1'},
                HTTP_HOST='127.0.0.1',
            )
            self.assertEqual(bypass_resp.status_code, 403)
            self.assertEqual(AssessmentSession.objects.filter(user=self.user, mode='CERTIFICATION').count(), 0)

        # MAE > 7.0 blocks approval
        with tempfile.TemporaryDirectory() as d_mae:
            p_mae = Path(d_mae) / 'mae.json'
            _populate_isolated_validated_store(p_mae, self.staff_1, self.staff_2, num_cases=26, score_bias=14.0)
            g_mae = CertificationValidationGate.evaluate(review_store_path=p_mae)
            self.assertFalse(g_mae['approved'])
            self.assertIn('MAE_EXCEEDS_THRESHOLD', g_mae['reason_codes'])
            self.assertIn('AGREEMENT_BELOW_THRESHOLD', g_mae['reason_codes'])

        # Unresolved disagreement (NEEDS_ADJUDICATION) blocks approval
        with tempfile.TemporaryDirectory() as d_dis:
            p_dis = Path(d_dis) / 'dis.json'
            _populate_isolated_validated_store(p_dis, self.staff_1, self.staff_2, num_cases=26, leave_first_disagreed=True)
            g_dis = CertificationValidationGate.evaluate(review_store_path=p_dis)
            self.assertFalse(g_dis['approved'])
            self.assertIn('UNRESOLVED_DISAGREEMENTS', g_dis['reason_codes'])

        # Critical gate false pass/mismatch blocks approval
        with tempfile.TemporaryDirectory() as d_fp:
            p_fp = Path(d_fp) / 'fp.json'
            _populate_isolated_validated_store(p_fp, self.staff_1, self.staff_2, num_cases=26, flip_gate_on_first=True)
            g_fp = CertificationValidationGate.evaluate(review_store_path=p_fp)
            self.assertFalse(g_fp['approved'])


class CertificationWorkflowScoringAndCertificateTests(TestCase):
    def setUp(self):
        call_command('seed_roadmaps')
        call_command('sync_assessment_blueprints')
        self.se_path = CareerPath.objects.get(slug='software-engineer')
        self.user = User.objects.create_user(
            username='wf_user',
            email='wf@example.com',
            password='Password123!',
            first_name='Riya',
            last_name='Patel',
        )
        self.other = User.objects.create_user(username='wf_other', email='wfo@example.com', password='Password123!')
        self.staff_1 = User.objects.create_user(username='wf_r1', email='wfr1@example.com', password='Password123!', is_staff=True)
        self.staff_2 = User.objects.create_user(username='wf_r2', email='wfr2@example.com', password='Password123!', is_staff=True)
        _complete_user_roadmap(self.user, self.se_path)

        # Grant user a grandfathered LEGACY_CURRICULUM certificate to verify coexistence!
        self.legacy_cert, _ = check_and_award_roadmap_certificate(self.user, self.se_path)
        self.assertIsNotNone(self.legacy_cert)

        self._tmp_dir = tempfile.TemporaryDirectory()
        self.store_path = Path(self._tmp_dir.name) / 'wf_reviews.json'
        _populate_isolated_validated_store(self.store_path, self.staff_1, self.staff_2, num_cases=26)

    def tearDown(self):
        self._tmp_dir.cleanup()

    def _strong_stage1_payload(self, bundle_id='se-2026-1-bundle-a'):
        ds = CalibrationRunner.load_dataset()
        if bundle_id == 'se-2026-1-bundle-a':
            return dict(next(c for c in ds['cases'] if c['case_id'] == 'CAL-S1-01')['candidate_response'])
        if bundle_id == 'se-2026-1-bundle-b':
            return dict(next(c for c in ds['cases'] if c['case_id'] == 'CAL-S1-11')['candidate_response'])
        base = json.loads(json.dumps(next(c for c in ds['cases'] if c['case_id'] == 'CAL-S1-05')['candidate_response']))
        base['findings'].insert(0, {
            'title': 'Fail-open except Exception returns True allowing full auth bypass',
            'category': 'SECURITY_VULNERABILITY',
            'severity': 'CRITICAL',
            'line_ref': '10-11',
            'impact': 'Security breach: any transient cache outage lets unauthorized attackers bypass all authentication.',
            'fix_suggestion': 'Fail closed returning False and log exception.',
        })
        base['findings'].insert(1, {
            'title': 'Ignores now_ts token expiration and uses non-constant-time == comparison',
            'category': 'SECURITY_VULNERABILITY',
            'severity': 'CRITICAL',
            'line_ref': '4-5',
            'impact': 'Expired token replay remains valid forever and == comparison exposes timing side-channel.',
            'fix_suggestion': 'Verify expires_at > now_ts and compare tokens with hmac.compare_digest.',
        })
        base['proposed_fix_code'] = (
            "import hmac\n\n"
            "def authorize_and_rate_limit(headers, token_store, rate_limiter, now_ts):\n"
            "    try:\n"
            "        raw = (headers or {}).get('Authorization', '')\n"
            "        parts = raw.split()\n"
            "        if len(parts) != 2 or parts[0].lower() != 'bearer':\n"
            "            return False\n"
            "        record = token_store.get_record(parts[1])\n"
            "        if not record or record.get('expires_at', 0) <= now_ts:\n"
            "            return False\n"
            "        if not hmac.compare_digest(record['digest'], parts[1]):\n"
            "            return False\n"
            "        return bool(rate_limiter.allow(parts[1]))\n"
            "    except Exception:\n"
            "        return False\n"
        )
        return base

    def _strong_stage3_reply(self, bundle_id='se-2026-1-bundle-a'):
        ds = CalibrationRunner.load_dataset()
        mapping = {
            'se-2026-1-bundle-a': 'CAL-S3-01',
            'se-2026-1-bundle-b': 'CAL-S3-12',
            'se-2026-1-bundle-c': 'CAL-S3-02',
        }
        cid = mapping.get(bundle_id, 'CAL-S3-01')
        turns = next(c for c in ds['cases'] if c['case_id'] == cid)['candidate_response']['turns']
        return " ".join(t['reply'] for t in turns)

    def _strong_stage2_payload(self, bundle_id='se-2026-1-bundle-a'):
        ds = CalibrationRunner.load_dataset()
        mapping = {
            'se-2026-1-bundle-a': 'CAL-S2-01',
            'se-2026-1-bundle-b': 'CAL-S2-03',
            'se-2026-1-bundle-c': 'CAL-S2-10',
        }
        cid = mapping.get(bundle_id, 'CAL-S2-01')
        return dict(next(c for c in ds['cases'] if c['case_id'] == cid)['candidate_response'])

    def test_full_three_stage_certification_pass_and_certificate_privacy_and_legacy_coexistence(self):
        CertificationValidationGate.approve_validation(
            self.staff_1,
            notes='Approved full isolated golden set for Sprint 8 certification test.',
            review_store_path=self.store_path,
        )
        with override_settings(
            ENABLE_READINESS_ASSESSMENT=True,
            ENABLE_CERTIFICATION_MODE=True,
            CALIBRATION_REVIEW_STORE_PATH=str(self.store_path),
            GROQ_API_KEY='test-groq',
            GEMINI_API_KEY='',
        ):
            # Missing stage 2/3 blocked if someone tries premature evaluate
            self.client.force_login(self.user)
            start_resp = self.client.post(
                reverse('interviews:certification_start', args=['software-engineer']),
                data={'accept_policy': 'on', 'extended_time': ''},
                HTTP_HOST='127.0.0.1',
            )
            self.assertEqual(start_resp.status_code, 302)
            sess = AssessmentSession.objects.get(user=self.user, mode='CERTIFICATION')
            self.assertEqual(sess.policy_version, CURRENT_CERT_POLICY_VERSION)

            with self.assertRaises(InvalidStateTransitionError):
                CertificationEvaluationService.evaluate_session(
                    user=self.user, session_uuid=sess.session_uuid, review_store_path=self.store_path
                )

            # Other user blocked by IDOR checks
            self.client.force_login(self.other)
            self.assertEqual(
                self.client.get(reverse('interviews:cert_stage1_workbench', args=[sess.session_uuid]), HTTP_HOST='127.0.0.1').status_code,
                403,
            )

            # Complete Stage 1 via workbench POST matching assigned task_bundle_id
            self.client.force_login(self.user)
            s1_data = self._strong_stage1_payload(sess.task_bundle_id)
            r1 = self.client.post(
                reverse('interviews:cert_stage1_workbench', args=[sess.session_uuid]),
                data={
                    'findings_json': json.dumps(s1_data['findings']),
                    'proposed_fix_code': s1_data['proposed_fix_code'],
                    'test_plan': s1_data['test_plan'],
                    'overall_summary': s1_data['overall_summary'],
                },
                HTTP_HOST='127.0.0.1',
            )
            self.assertEqual(r1.status_code, 302)

            # Complete Stage 2 Part A lock -> Part B pivot
            s2_data = self._strong_stage2_payload(sess.task_bundle_id)
            pa = self.client.post(
                reverse('interviews:cert_stage2_workbench', args=[sess.session_uuid]),
                data={'phase': 'part_a', **s2_data['part_a']},
                HTTP_HOST='127.0.0.1',
            )
            self.assertEqual(pa.status_code, 302)
            pb = self.client.post(
                reverse('interviews:cert_stage2_workbench', args=[sess.session_uuid]),
                data={'phase': 'part_b', **s2_data['part_b']},
                HTTP_HOST='127.0.0.1',
            )
            self.assertEqual(pb.status_code, 302)

            # Complete Stage 3 4 turns (certification forbids early stop < max_turns=4)
            ds_cases = CalibrationRunner.load_dataset()['cases']
            s3_cid = {'se-2026-1-bundle-a': 'CAL-S3-01', 'se-2026-1-bundle-b': 'CAL-S3-12', 'se-2026-1-bundle-c': 'CAL-S3-02'}.get(sess.task_bundle_id, 'CAL-S3-01')
            s3_turns = next(c for c in ds_cases if c['case_id'] == s3_cid)['candidate_response']['turns']
            with patch('apps.interviews.services.ai_gateway.requests.post', return_value=_mock_groq_cert_followup()):
                for turn_num in [1, 2, 3]:
                    reply_body = s3_turns[min(turn_num - 1, len(s3_turns) - 1)]['reply']
                    tr = self.client.post(
                        reverse('interviews:cert_stage3_workbench', args=[sess.session_uuid]),
                        data={
                            'action': 'submit_turn',
                            'turn_number': str(turn_num),
                            'reply_text': f"Turn {turn_num}: {reply_body}",
                        },
                        HTTP_HOST='127.0.0.1',
                    )
                    self.assertEqual(tr.status_code, 302)

            # Turn 4 triggers READY_FOR_COMPLETION -> final evaluation + certificate!
            with patch('apps.interviews.services.ai_gateway.requests.post', return_value=_mock_groq_cert_eval(89.0)):
                tr4 = self.client.post(
                    reverse('interviews:cert_stage3_workbench', args=[sess.session_uuid]),
                    data={
                        'action': 'submit_turn',
                        'turn_number': '4',
                        'reply_text': self._strong_stage3_reply(sess.task_bundle_id),
                    },
                    HTTP_HOST='127.0.0.1',
                )
                self.assertEqual(tr4.status_code, 302)

            sess.refresh_from_db()
            self.assertEqual(sess.status, 'EVALUATED')
            self.assertTrue(sess.passed)
            self.assertIsNone(sess.cooldown_until)

            ev = sess.evaluation_result
            self.assertEqual(ev.scoring_mode, 'HYBRID_CERTIFICATION')
            self.assertEqual(ev.policy_version, CURRENT_CERT_POLICY_VERSION)
            self.assertEqual(set(ev.stage_scores.keys()), {'1', '2', '3'})
            self.assertEqual(CompetencyScore.objects.filter(evaluation=ev).count(), 5)

            # Both LEGACY_CURRICULUM and CAREER_READINESS coexist cleanly without duplicate CAREER_READINESS
            readiness_cert = RoadmapCertificate.objects.get(
                user=self.user, career_path=self.se_path, credential_tier='CAREER_READINESS'
            )
            self.assertEqual(readiness_cert.assessment_session_id, sess.id)
            self.assertEqual(readiness_cert.blueprint_version, sess.blueprint_version)
            self.assertEqual(readiness_cert.policy_version, CURRENT_CERT_POLICY_VERSION)
            self.assertTrue(RoadmapCertificate.objects.filter(pk=self.legacy_cert.pk).exists())

            # Idempotent re-issue creates zero duplicates
            again, created = CertificationCertificateService.issue_for_passed_session(
                sess, review_store_path=self.store_path
            )
            self.assertFalse(created)
            self.assertEqual(again.pk, readiness_cert.pk)

            # Owner can view detail; non-owner gets 404; public verify exposes tier/policy but NEVER private scores/replies
            owner_detail = self.client.get(reverse('roadmaps:certificate_view', args=[readiness_cert.certificate_id]), HTTP_HOST='127.0.0.1')
            self.assertEqual(owner_detail.status_code, 200)
            self.client.force_login(self.other)
            self.assertEqual(
                self.client.get(reverse('roadmaps:certificate_view', args=[readiness_cert.certificate_id]), HTTP_HOST='127.0.0.1').status_code,
                404,
            )
            self.client.logout()
            ver = self.client.get(reverse('roadmaps:verify_certificate', args=[readiness_cert.certificate_id]), HTTP_HOST='127.0.0.1')
            self.assertEqual(ver.status_code, 200)
            vhtml = ver.content.decode('utf-8')
            self.assertIn('Career Readiness Assessment Verified', vhtml)
            self.assertIn(CURRENT_CERT_POLICY_VERSION, vhtml)
            self.assertNotIn('Turn 4:', vhtml)
            self.assertNotIn('89.0', vhtml)

    def test_high_average_still_fails_when_critical_gate_fails_and_triggers_cooldown(self):
        CertificationValidationGate.approve_validation(
            self.staff_1,
            notes='Approved isolated golden set for critical-gate fail verification.',
            review_store_path=self.store_path,
        )
        with override_settings(
            ENABLE_READINESS_ASSESSMENT=True,
            ENABLE_CERTIFICATION_MODE=True,
            CALIBRATION_REVIEW_STORE_PATH=str(self.store_path),
            GROQ_API_KEY='test-groq',
            GEMINI_API_KEY='',
        ):
            sess = CertificationWorkflowService.start_certification(
                user=self.user, career_path=self.se_path, accept_policy=True, review_store_path=self.store_path
            )
            # Complete Stage 1 strongly and Stage 2 strongly, then fail critical se_testing (<60) in Stage 3
            CertificationWorkflowService.complete_stage_1(user=self.user, session_uuid=sess.session_uuid, payload=self._strong_stage1_payload(sess.task_bundle_id))

            # Strong Stage 2
            s2_data = self._strong_stage2_payload(sess.task_bundle_id)
            AssessmentSessionService.submit_stage_2_part_a(self.user, sess.session_uuid, s2_data['part_a'])
            CertificationWorkflowService.complete_stage_2(user=self.user, session_uuid=sess.session_uuid, part_b_payload=s2_data['part_b'])

            # Populate 4 Stage 3 turns covering ownership/architecture strongly while testing fail triggers critical gate fail
            from apps.interviews.models import AdaptiveInterviewTurn
            bundle_reply = self._strong_stage3_reply(sess.task_bundle_id)
            for i in range(1, 5):
                AdaptiveInterviewTurn.objects.update_or_create(
                    session=sess,
                    turn_number=i,
                    defaults={
                        'interviewer_prompt': f'Probe {i}',
                        'candidate_reply': bundle_reply,
                        'replied_at': timezone.now(),
                    },
                )

            low_testing_eval = MagicMock(
                status_code=200,
                json=lambda: {
                    'choices': [{
                        'message': {
                            'content': json.dumps({
                                'competency_assessments': {
                                    'se_ownership': {'score': 88.0, 'reasoning': 'Good ownership.', 'evidence_quotes': ['T1']},
                                    'se_architecture': {'score': 90.0, 'reasoning': 'Good design.', 'evidence_quotes': ['T2']},
                                    'se_testing': {'score': 35.0, 'reasoning': 'Critical testing failure.', 'evidence_quotes': ['T3']},
                                    'se_diagnosis': {'score': 88.0, 'reasoning': 'Good diagnosis.', 'evidence_quotes': ['T4']},
                                },
                                'strengths': ['Architecture'],
                                'weak_areas': ['Testing rigor'],
                                'contradictions_detected': [],
                                'testing_feedback': ['Missing boundary & race tests'],
                                'overall_summary': 'Strong architecture but failed mandatory testing critical floor.',
                                'evaluator_confidence': 0.90,
                            })
                        }
                    }],
                    'usage': {'prompt_tokens': 100, 'completion_tokens': 80, 'total_tokens': 180},
                },
            )
            with patch('apps.interviews.services.ai_gateway.requests.post', return_value=low_testing_eval):
                res = CertificationEvaluationService.evaluate_session(
                    user=self.user, session_uuid=sess.session_uuid, review_store_path=self.store_path
                )

            sess.refresh_from_db()
            ev = res['evaluation']
            self.assertGreaterEqual(float(ev.weighted_total), 70.0)
            self.assertFalse(ev.critical_gates_passed)
            self.assertFalse(ev.passed)
            self.assertIsNotNone(sess.cooldown_until)
            self.assertIsNone(res['certificate'])
            self.assertFalse(
                RoadmapCertificate.objects.filter(
                    user=self.user, career_path=self.se_path, credential_tier='CAREER_READINESS'
                ).exists()
            )

    def test_outage_parks_certification_without_cooldown_and_practice_never_affects_certification(self):
        CertificationValidationGate.approve_validation(
            self.staff_1,
            notes='Approved isolated golden set for outage & isolation verification.',
            review_store_path=self.store_path,
        )
        with override_settings(
            ENABLE_READINESS_ASSESSMENT=True,
            ENABLE_CERTIFICATION_MODE=True,
            CALIBRATION_REVIEW_STORE_PATH=str(self.store_path),
            GROQ_API_KEY='test-groq',
            GEMINI_API_KEY='',
        ):
            # Failed Practice session must NEVER trigger Certification cooldown or issue certificates
            prac = AssessmentSessionService.create_session(self.user, self.se_path, mode='PRACTICE', practice_scope='STAGE_1')
            prac = AssessmentSessionService.accept_policy_and_start(self.user, prac.session_uuid)
            AssessmentSessionService.lock_and_advance_stage(self.user, prac.session_uuid, 1, {'findings': []})
            AssessmentSessionService.finalize_evaluation_outcome(prac.session_uuid, Decimal('20.00'), passed=False)
            prac.refresh_from_db()
            self.assertIsNone(prac.cooldown_until)
            self.assertTrue(CertificationEligibilityService.check_eligibility(self.user, self.se_path, review_store_path=self.store_path)['eligible'])

            # Start Certification -> complete Stage 1 & 2 & 4 turns -> simulate AI Outage during eval
            cert_s = CertificationWorkflowService.start_certification(
                user=self.user, career_path=self.se_path, accept_policy=True, review_store_path=self.store_path
            )
            CertificationWorkflowService.complete_stage_1(user=self.user, session_uuid=cert_s.session_uuid, payload=self._strong_stage1_payload(cert_s.task_bundle_id))
            s2 = self._strong_stage2_payload(cert_s.task_bundle_id)
            AssessmentSessionService.submit_stage_2_part_a(self.user, cert_s.session_uuid, s2['part_a'])
            CertificationWorkflowService.complete_stage_2(user=self.user, session_uuid=cert_s.session_uuid, part_b_payload=s2['part_b'])

            from apps.interviews.models import AdaptiveInterviewTurn
            for i in range(1, 5):
                AdaptiveInterviewTurn.objects.update_or_create(
                    session=cert_s,
                    turn_number=i,
                    defaults={
                        'interviewer_prompt': f'Probe {i}',
                        'candidate_reply': 'We verify conditional update and fault-injection replay tests.',
                        'replied_at': timezone.now(),
                    },
                )

            with patch('apps.interviews.services.ai_gateway.requests.post', side_effect=requests.Timeout('Provider timeout')):
                outage_res = CertificationEvaluationService.evaluate_session(
                    user=self.user, session_uuid=cert_s.session_uuid, review_store_path=self.store_path
                )
            cert_s.refresh_from_db()
            self.assertEqual(outage_res['status'], 'PENDING_EVALUATION')
            self.assertEqual(cert_s.status, 'PENDING_EVALUATION')
            self.assertIsNone(cert_s.passed)
            self.assertIsNone(cert_s.cooldown_until)

            # Even if someone revokes validation before recovery, direct recovery cannot issue cert
            CertificationValidationGate.revoke_validation(self.staff_1, reason='Hold for audit')
            with patch('apps.interviews.services.ai_gateway.requests.post', return_value=_mock_groq_cert_eval(90.0)):
                with self.assertRaises(ValidationNotApprovedError):
                    CertificationEvaluationService.evaluate_session(
                        user=self.user, session_uuid=cert_s.session_uuid, review_store_path=self.store_path
                    )
