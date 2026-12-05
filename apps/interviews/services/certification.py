"""
Certification Mode Eligibility, Versioned Policy, Full-Assessment Orchestration,
Hybrid Multi-Stage Evaluation, Retake Cooldown, and Certificate Issuance Services.

Reuses existing Stage 1-3 evaluators, Stage3OwnershipEngine, AssessmentSessionService,
AssessmentAIService, BlueprintRegistryService, and RoadmapCertificate infrastructure.
Enforces the independent Human Validation Gate on every start, evaluate, and issue path.
"""

from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from django.conf import settings
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.interviews.models import (
    AdaptiveInterviewTurn,
    AssessmentSession,
    AssessmentStageResponse,
    CompetencyScore,
    EvaluationResult,
    RoleAssessmentBlueprint,
)
from apps.interviews.services.ai_gateway import AIGatewayOutageError
from apps.interviews.services.assessment_session import (
    AssessmentSessionService,
    ConcurrencyConflictError,
    CooldownActiveError,
    EligibilityError,
    InvalidStateTransitionError,
    StageLockedError,
)
from apps.interviews.services.blueprint_loader import (
    BlueprintRegistryService,
    PILOT_ACTIVE_ROLE_SLUGS,
)
from apps.interviews.services.certification_validation import (
    CertificationValidationGate,
    ValidationNotApprovedError,
)
from apps.interviews.services.stage1_evaluator import Stage1DeterministicEvaluator
from apps.interviews.services.stage2_evaluator import Stage2DeterministicEvaluator
from apps.interviews.services.stage3_engine import Stage3OwnershipEngine
from apps.interviews.services.stage3_evaluator import Stage3OwnershipEvaluator
from apps.roadmaps.models import (
    CareerPath,
    RoadmapCertificate,
    Topic,
    UserRoadmap,
    generate_certificate_id,
)


CURRENT_CERT_POLICY_VERSION = 'cert-pol-2026.1'

CERTIFICATION_POLICIES: Dict[str, Dict[str, Any]] = {
    'cert-pol-2026.1': {
        'version': 'cert-pol-2026.1',
        'required_role_slug': 'software-engineer',
        'required_stages': [1, 2, 3],
        'overall_passing_score': 70.0,
        'cooldown_hours': 24,
        'requires_roadmap_completion': True,
        'requires_human_validation_gate': True,
        'allow_early_stop_stage3': False,
        'retake_notes': 'Failed certification attempts trigger a 24-hour cooldown; outages and abandoned sessions trigger zero failure cooldown.',
    },
}


def get_certification_policy(policy_version: str = CURRENT_CERT_POLICY_VERSION) -> Dict[str, Any]:
    return CERTIFICATION_POLICIES.get(policy_version, CERTIFICATION_POLICIES[CURRENT_CERT_POLICY_VERSION])


class CertificationEligibilityService:
    """Authoritative server-side prerequisite and gate checker for Certification Mode."""

    @classmethod
    def check_eligibility(
        cls,
        user,
        career_path: CareerPath,
        *,
        now=None,
        review_store_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        now = now or timezone.now()
        reasons: List[str] = []
        messages_list: List[str] = []

        if not user or not getattr(user, 'is_authenticated', False):
            reasons.append('UNAUTHENTICATED')
            messages_list.append("Sign in to verify certification eligibility.")
            return {
                'eligible': False,
                'reasons': reasons,
                'primary_reason': reasons[0],
                'human_message': messages_list[0],
                'messages': messages_list,
                'blueprint': None,
                'enrollment': None,
                'roadmap_summary': {'completed': 0, 'total': 0, 'pct': 0},
                'active_session': None,
                'cooldown_until': None,
                'existing_certificate': None,
                'validation': {'approved': False, 'status': 'BLOCKED', 'failures': []},
                'policy': get_certification_policy(),
            }

        readiness_on = bool(getattr(settings, 'ENABLE_READINESS_ASSESSMENT', False))
        cert_on = bool(getattr(settings, 'ENABLE_CERTIFICATION_MODE', False))
        if not (readiness_on and cert_on):
            reasons.append('CERTIFICATION_DISABLED')
            messages_list.append("Formal Certification Mode is currently disabled in platform deployment settings.")

        role_active = career_path.slug in PILOT_ACTIVE_ROLE_SLUGS
        if not role_active:
            reasons.append('ROLE_INACTIVE')
            messages_list.append(f"Certification is not yet active for '{career_path.name}'.")

        blueprint = (
            RoleAssessmentBlueprint.objects.filter(career_path=career_path, is_active=True).first()
            if role_active else None
        )
        if role_active and not blueprint:
            reasons.append('BLUEPRINT_UNAVAILABLE')
            messages_list.append(f"No active assessment blueprint found for '{career_path.name}'.")

        enrollment = UserRoadmap.objects.filter(user=user, career_path=career_path).first()
        total_topics = Topic.objects.filter(milestone__career_path=career_path).count()
        completed_topics = enrollment.topic_progress.filter(is_completed=True).count() if enrollment else 0
        pct = int((completed_topics / total_topics) * 100) if total_topics > 0 else 0
        if (not enrollment) or total_topics == 0 or completed_topics < total_topics:
            reasons.append('ROADMAP_INCOMPLETE')
            messages_list.append(
                f"Complete 100% of the {career_path.name} roadmap ({completed_topics}/{total_topics} topics completed)."
            )

        existing_cert = RoadmapCertificate.objects.filter(
            user=user,
            career_path=career_path,
            is_valid=True,
            credential_tier='CAREER_READINESS',
        ).first()
        if existing_cert:
            reasons.append('ALREADY_CERTIFIED')
            messages_list.append(
                f"You already hold a Career Readiness Certificate ({existing_cert.certificate_id})."
            )

        active_session = AssessmentSession.objects.filter(
            user=user,
            career_path=career_path,
            mode='CERTIFICATION',
            status__in=AssessmentSession.ACTIVE_CERT_STATUSES,
        ).order_by('-created_at').first()
        if active_session:
            # Expire timed-out stage sessions cleanly so candidates aren't trapped forever
            if (
                active_session.status in {'STAGE_1', 'STAGE_2', 'STAGE_3'}
                and active_session.stage_expires_at
                and now > active_session.stage_expires_at + timedelta(seconds=30)
            ):
                AssessmentSessionService.mark_expired(active_session.session_uuid)
                active_session = None
            else:
                reasons.append('ASSESSMENT_ALREADY_ACTIVE')
                messages_list.append(
                    f"An active certification attempt is already in progress (status: {active_session.status})."
                )

        cooldown_session = AssessmentSession.objects.filter(
            user=user,
            career_path=career_path,
            mode='CERTIFICATION',
            status='EVALUATED',
            passed=False,
            cooldown_until__gt=now,
        ).order_by('-cooldown_until').first()
        cooldown_until = cooldown_session.cooldown_until if cooldown_session else None
        if cooldown_until:
            reasons.append('RETAKE_COOLDOWN_ACTIVE')
            messages_list.append(
                f"Retake cooldown is active until {cooldown_until.strftime('%Y-%m-%d %H:%M UTC')}."
            )

        bp_ver = blueprint.version if blueprint else 'se-bp-2026.1'
        validation_report = CertificationValidationGate.evaluate(
            blueprint_version=bp_ver,
            calibration_version='se-cal-2026.1',
            policy_version=CURRENT_CERT_POLICY_VERSION,
            review_store_path=review_store_path,
        )
        if not validation_report['approved']:
            reasons.append('VALIDATION_NOT_APPROVED')
            messages_list.append(
                "Certification issuance and formal attempts are paused pending independent human golden-set validation."
            )

        eligible = len(reasons) == 0
        return {
            'eligible': eligible,
            'reasons': reasons,
            'primary_reason': reasons[0] if reasons else None,
            'human_message': messages_list[0] if messages_list else 'All certification prerequisites and validation checks passed.',
            'messages': messages_list,
            'blueprint': blueprint,
            'enrollment': enrollment,
            'roadmap_summary': {'completed': completed_topics, 'total': total_topics, 'pct': pct},
            'active_session': active_session,
            'cooldown_until': cooldown_until,
            'existing_certificate': existing_cert,
            'validation': validation_report,
            'policy': get_certification_policy(),
        }


class CertificationWorkflowService:
    """Server-authoritative three-stage Certification lifecycle reusing existing stage engines."""

    @classmethod
    def start_certification(
        cls,
        *,
        user,
        career_path: CareerPath,
        accept_policy: bool = False,
        extended_time: bool = False,
        review_store_path: Optional[Path] = None,
    ) -> AssessmentSession:
        """
        Atomically verifies all eligibility criteria and validation gate before creating
        and starting a formal Certification attempt. Never trusts frontend state.
        """
        if not accept_policy:
            raise ValidationError("Explicit certification policy and consent acceptance is required.")

        elig = CertificationEligibilityService.check_eligibility(
            user,
            career_path,
            review_store_path=review_store_path,
        )
        if elig['active_session']:
            active = elig['active_session']
            if active.status == 'CREATED':
                return AssessmentSessionService.accept_policy_and_start(user, active.session_uuid)
            return active

        reasons = elig['reasons']
        if 'VALIDATION_NOT_APPROVED' in reasons:
            raise ValidationNotApprovedError(
                "Certification assessment blocked: human golden-set validation gate is not approved."
            )
        if 'RETAKE_COOLDOWN_ACTIVE' in reasons:
            raise CooldownActiveError(elig['human_message'], cooldown_until=elig['cooldown_until'])
        if not elig['eligible']:
            raise EligibilityError(elig['human_message'])

        try:
            session = AssessmentSessionService.create_session(
                user=user,
                career_path=career_path,
                mode='CERTIFICATION',
                practice_scope='FULL',
                extended_time=extended_time,
                policy_version=CURRENT_CERT_POLICY_VERSION,
            )
            session = AssessmentSessionService.accept_policy_and_start(user, session.session_uuid)
            return session
        except ConcurrencyConflictError:
            existing = AssessmentSession.objects.filter(
                user=user,
                career_path=career_path,
                mode='CERTIFICATION',
                status__in=AssessmentSession.ACTIVE_CERT_STATUSES,
            ).order_by('-created_at').first()
            if existing:
                return existing
            raise

    @classmethod
    def abandon_certification(cls, user, session_uuid) -> AssessmentSession:
        """
        Cancels an unsubmitted active Certification attempt cleanly without failure verdict
        or 24h cooldown (and without touching Practice Mode history or certificates).
        """
        now = timezone.now()
        with transaction.atomic():
            session = AssessmentSession.objects.select_for_update().filter(
                session_uuid=session_uuid
            ).first()
            if not session:
                raise ValidationError("Assessment session not found.")
            if session.user_id != user.id:
                raise PermissionDenied("You do not have permission to abandon this session.")
            if session.mode != 'CERTIFICATION':
                raise ValidationError("This action only applies to Certification sessions.")
            if session.status not in {'CREATED', 'STAGE_1', 'STAGE_2', 'STAGE_3', 'PAUSED_OUTAGE'}:
                raise InvalidStateTransitionError(f"Cannot abandon certification from '{session.status}'.")
            session.status = 'CANCELLED'
            session.cooldown_until = None
            session.stage_expires_at = None
            session.submitted_at = session.submitted_at or now
            session.save(update_fields=['status', 'cooldown_until', 'stage_expires_at', 'submitted_at', 'updated_at'])
            return session

    @classmethod
    def _assert_session_version_and_role_consistent(cls, session: AssessmentSession) -> None:
        if session.career_path.slug not in PILOT_ACTIVE_ROLE_SLUGS:
            raise EligibilityError(f"Certification is inactive for '{session.career_path.name}'.")
        if not session.blueprint.is_active or session.blueprint_version != session.blueprint.version:
            raise InvalidStateTransitionError(
                "Assessment blueprint was updated or deactivated during this session."
            )
        if (session.policy_version or '') != CURRENT_CERT_POLICY_VERSION:
            raise InvalidStateTransitionError(
                "Certification policy version does not match the active policy."
            )

    @classmethod
    def complete_stage_1(cls, *, user, session_uuid, payload: Dict[str, Any]) -> AssessmentSession:
        now = timezone.now()
        with transaction.atomic():
            session = AssessmentSession.objects.select_for_update().filter(
                session_uuid=session_uuid
            ).first()
            if not session:
                raise ValidationError("Assessment session not found.")
            if session.user_id != user.id:
                raise PermissionDenied("You do not have permission to access this session.")
            if session.mode != 'CERTIFICATION':
                raise ValidationError("Invalid session mode for certification Stage 1.")
            cls._assert_session_version_and_role_consistent(session)
            if session.status != 'STAGE_1' or session.current_stage != 1:
                raise InvalidStateTransitionError(f"Cannot submit Stage 1 while session is '{session.status}'.")
            if session.stage_expires_at and now > session.stage_expires_at + timedelta(seconds=30):
                AssessmentSessionService.mark_expired(session.session_uuid)
                raise InvalidStateTransitionError("Stage 1 timer has expired.")
            stage_resp = AssessmentStageResponse.objects.select_for_update().get(session=session, stage_number=1)
            if stage_resp.is_locked:
                raise StageLockedError("Stage 1 is already locked and cannot be overwritten.")
            rubric_defs = session.rubric_snapshot or session.blueprint.competency_definitions
            det_res = Stage1DeterministicEvaluator.evaluate_payload(
                snapshot=stage_resp.task_snapshot or {},
                response_payload=payload,
                rubric_defs=rubric_defs,
                career_path_id=session.career_path_id,
            )
            return AssessmentSessionService.lock_and_advance_stage(
                user=user,
                session_uuid=session_uuid,
                stage_number=1,
                final_payload=payload,
                deterministic_result=det_res,
            )

    @classmethod
    def complete_stage_2(cls, *, user, session_uuid, part_b_payload: Dict[str, Any]) -> AssessmentSession:
        now = timezone.now()
        with transaction.atomic():
            session = AssessmentSession.objects.select_for_update().filter(
                session_uuid=session_uuid
            ).first()
            if not session:
                raise ValidationError("Assessment session not found.")
            if session.user_id != user.id:
                raise PermissionDenied("You do not have permission to access this session.")
            if session.mode != 'CERTIFICATION':
                raise ValidationError("Invalid session mode for certification Stage 2.")
            cls._assert_session_version_and_role_consistent(session)
            if session.status != 'STAGE_2' or session.current_stage != 2:
                raise InvalidStateTransitionError(f"Cannot submit Stage 2 while session is '{session.status}'.")
            if session.stage_expires_at and now > session.stage_expires_at + timedelta(seconds=30):
                AssessmentSessionService.mark_expired(session.session_uuid)
                raise InvalidStateTransitionError("Stage 2 timer has expired.")

            stage_resp = AssessmentStageResponse.objects.select_for_update().get(session=session, stage_number=2)
            if stage_resp.is_locked:
                raise StageLockedError("Stage 2 is already locked and cannot be overwritten.")
            if stage_resp.part_a_submitted_at is None:
                raise InvalidStateTransitionError("Stage 2 Phase A baseline must be locked before Phase B.")

            merged = dict(stage_resp.response_payload or {})
            merged['part_b'] = part_b_payload
            rubric_defs = session.rubric_snapshot or session.blueprint.competency_definitions
            det_res = Stage2DeterministicEvaluator.evaluate_payload(
                snapshot=stage_resp.task_snapshot or {},
                response_payload=merged,
                rubric_defs=rubric_defs,
                career_path_id=session.career_path_id,
            )
            updated = AssessmentSessionService.lock_and_advance_stage(
                user=user,
                session_uuid=session_uuid,
                stage_number=2,
                final_payload={'part_b': part_b_payload},
                deterministic_result=det_res,
            )
            Stage3OwnershipEngine.ensure_initial_turn(updated)
            return updated


class CertificationEvaluationService:
    """
    Aggregates Stages 1, 2, and 3 cleanly under frozen policy & blueprint weights,
    enforces critical competency floors and Human Validation Gate, and triggers
    certificate issuance only when strictly eligible and approved.
    """

    @classmethod
    def evaluate_session(
        cls,
        *,
        user,
        session_uuid,
        review_store_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        with transaction.atomic():
            session = AssessmentSession.objects.select_for_update().filter(
                session_uuid=session_uuid
            ).first()
            if not session:
                raise ValidationError("Assessment session not found.")
            if session.user_id != user.id:
                raise PermissionDenied("You do not have permission to evaluate this session.")
            if session.mode != 'CERTIFICATION':
                raise ValidationError("This service only evaluates formal Certification sessions.")
            if session.status == 'EVALUATED' and hasattr(session, 'evaluation_result'):
                cert = RoadmapCertificate.objects.filter(
                    assessment_session=session,
                    credential_tier='CAREER_READINESS',
                ).first()
                return {'status': 'EVALUATED', 'evaluation': session.evaluation_result, 'certificate': cert}
            if session.status == 'EVALUATING':
                raise ConcurrencyConflictError("Certification evaluation is already in progress.")
            if session.status not in {'STAGE_3', 'SUBMITTED', 'PENDING_EVALUATION'}:
                raise InvalidStateTransitionError(
                    f"Cannot evaluate Certification session from status '{session.status}'."
                )

            CertificationWorkflowService._assert_session_version_and_role_consistent(session)

            sr1 = AssessmentStageResponse.objects.filter(session=session, stage_number=1).first()
            sr2 = AssessmentStageResponse.objects.filter(session=session, stage_number=2).first()
            sr3 = AssessmentStageResponse.objects.filter(session=session, stage_number=3).first()
            if not (sr1 and sr1.is_locked and sr2 and sr2.is_locked and sr3):
                raise InvalidStateTransitionError(
                    "All three assessment stages must be completed before formal certification evaluation."
                )

            turns = list(AdaptiveInterviewTurn.objects.filter(session=session).order_by('turn_number'))
            min_turns, max_turns = Stage3OwnershipEngine.get_turn_bounds(session)
            allow_early = bool((session.blueprint.stopping_rules or {}).get('allow_early_stop_certification', False))
            required_turns = min_turns if allow_early else max_turns
            answered = [t for t in turns if t.replied_at is not None]
            if len(answered) < required_turns:
                raise ValidationError(
                    f"Complete at least {required_turns} Stage 3 defense turns before final certification evaluation."
                )

            policy_ver = session.policy_version
            gate = CertificationValidationGate.evaluate(
                blueprint_version=session.blueprint_version,
                calibration_version='se-cal-2026.1',
                policy_version=policy_ver,
                review_store_path=review_store_path,
            )
            if not gate['approved']:
                raise ValidationNotApprovedError(
                    "Certification evaluation blocked: human golden-set validation gate is not approved."
                )

            rubric_defs = session.rubric_snapshot or session.blueprint.competency_definitions
            s3_snapshot = sr3.task_snapshot or {}

            # Claim EVALUATING atomically before external AI call so concurrent requests cannot double-bill
            if session.status == 'STAGE_3':
                AssessmentSessionService.lock_and_advance_stage(
                    user=user,
                    session_uuid=session.session_uuid,
                    stage_number=3,
                    final_payload={'answered_turns': len(answered), 'completed': True},
                    deterministic_result=Stage3OwnershipEvaluator.analyze_deterministic_signals(turns, s3_snapshot),
                )
                session.refresh_from_db()
            session.status = 'EVALUATING'
            session.save(update_fields=['status', 'updated_at'])

        # Run Stage 3 hybrid AI scoring safely outside row lock; park cleanly on any outage
        try:
            s3_scored = Stage3OwnershipEvaluator.score_turns_with_ai(
                user=user,
                session=session,
                turns=turns,
                snapshot=s3_snapshot,
                rubric_defs=rubric_defs,
                ai_operation='CERTIFICATION_EVAL',
            )
        except Exception as exc:
            with transaction.atomic():
                s_lock = AssessmentSession.objects.select_for_update().get(session_uuid=session_uuid)
                if s_lock.status in {'STAGE_3', 'SUBMITTED', 'EVALUATING'}:
                    if s_lock.status == 'STAGE_3':
                        s_lock.status = 'SUBMITTED'
                        s_lock.save(update_fields=['status', 'updated_at'])
                    AssessmentSessionService.mark_pending_evaluation(session_uuid)
            if isinstance(exc, AIGatewayOutageError):
                return {'status': 'PENDING_EVALUATION', 'evaluation': None, 'certificate': None}
            raise

        try:
            with transaction.atomic():
                s_lock = AssessmentSession.objects.select_for_update().get(session_uuid=session_uuid)
                if s_lock.status == 'EVALUATED' and hasattr(s_lock, 'evaluation_result'):
                    cert = RoadmapCertificate.objects.filter(
                        assessment_session=s_lock,
                        credential_tier='CAREER_READINESS',
                    ).first()
                    return {'status': 'EVALUATED', 'evaluation': s_lock.evaluation_result, 'certificate': cert}
                if s_lock.user_id != user.id:
                    raise PermissionDenied("You do not have permission to evaluate this session.")
                if s_lock.status not in {'STAGE_3', 'SUBMITTED', 'EVALUATING', 'PENDING_EVALUATION'}:
                    raise InvalidStateTransitionError(
                        f"Cannot finalize evaluation from status '{s_lock.status}'."
                    )

                if s_lock.status == 'STAGE_3':
                    AssessmentSessionService.lock_and_advance_stage(
                        user=user,
                        session_uuid=s_lock.session_uuid,
                        stage_number=3,
                        final_payload={'answered_turns': len(answered), 'completed': True},
                        deterministic_result=s3_scored['det'],
                    )
                else:
                    sr3_lock = AssessmentStageResponse.objects.select_for_update().get(session=s_lock, stage_number=3)
                    sr3_lock.deterministic_result = s3_scored['det']
                    sr3_lock.is_locked = True
                    sr3_lock.submitted_at = sr3_lock.submitted_at or timezone.now()
                    sr3_lock.save(update_fields=['deterministic_result', 'is_locked', 'submitted_at'])

                s1_det = sr1.deterministic_result or {}
                s2_det = sr2.deterministic_result or {}
                s1_score = float(s1_det.get('weighted_total', 0.0))
                s2_score = float(s2_det.get('weighted_total', 0.0))
                s3_score = float(s3_scored['weighted_total'])

                stage_weights = s_lock.blueprint.stage_weights or {'1': 0.35, '2': 0.35, '3': 0.30}
                w1 = float(stage_weights.get('1', 0.35))
                w2 = float(stage_weights.get('2', 0.35))
                w3 = float(stage_weights.get('3', 0.30))
                overall_score = round((w1 * s1_score) + (w2 * s2_score) + (w3 * s3_score), 2)

                # Aggregate each blueprint competency across all stages that assess it
                comp_stage_entries: Dict[str, List[Tuple[float, Dict[str, Any]]]] = {}
                for entry in (s1_det.get('competency_breakdown') or []):
                    comp_stage_entries.setdefault(entry['code'], []).append((w1, entry))
                for entry in (s2_det.get('competency_breakdown') or []):
                    comp_stage_entries.setdefault(entry['code'], []).append((w2, entry))
                for entry in (s3_scored.get('competency_breakdown') or []):
                    comp_stage_entries.setdefault(entry['code'], []).append((w3, entry))

                policy = get_certification_policy(s_lock.policy_version or CURRENT_CERT_POLICY_VERSION)
                passing_threshold = float(s_lock.blueprint.passing_score or policy['overall_passing_score'])
                critical_gates_passed = bool(
                    s1_det.get('critical_gates_passed', True)
                    and s2_det.get('critical_gates_passed', True)
                    and s3_scored.get('critical_gates_passed', True)
                )

                aggregated_comps: List[Dict[str, Any]] = []
                remediations: List[Dict[str, Any]] = []
                for cdef in (s_lock.rubric_snapshot or s_lock.blueprint.competency_definitions):
                    code = cdef['code']
                    items = comp_stage_entries.get(code, [])
                    if items:
                        tot_w = sum(sw for sw, _ in items) or 1.0
                        avg_score = round(sum(sw * float(e['score']) for sw, e in items) / tot_w, 2)
                        reasoning_parts = [str(e.get('reasoning', '')).strip() for _, e in items if e.get('reasoning')]
                        quotes = []
                        topic_ids = []
                        for _, e in items:
                            quotes.extend(e.get('evidence_quotes') or [])
                            for tid in (e.get('recommended_topic_ids') or []):
                                if tid not in topic_ids:
                                    topic_ids.append(tid)
                    else:
                        avg_score = 0.0
                        reasoning_parts = ["No stage evidence recorded."]
                        quotes = []
                        topic_ids = []

                    is_crit = bool(cdef.get('is_critical'))
                    floor = float(cdef.get('critical_floor') or 60.0) if is_crit else None
                    gate_ok = (avg_score >= floor) if (is_crit and floor is not None) else True
                    if not gate_ok:
                        critical_gates_passed = False

                    aggregated_comps.append({
                        'code': code,
                        'name': cdef.get('name', code),
                        'weight': float(cdef.get('weight', 0.2)),
                        'is_critical': is_crit,
                        'critical_floor': floor,
                        'score': avg_score,
                        'gate_passed': gate_ok,
                        'reasoning': " | ".join(reasoning_parts)[:1500],
                        'evidence_quotes': quotes[:6],
                        'recommended_topic_ids': topic_ids,
                        'rubric_criteria_snapshot': cdef.get('rubric_bands', {}),
                    })
                    if avg_score < passing_threshold or not gate_ok:
                        remediations.append({
                            'competency_code': code,
                            'competency_name': cdef.get('name', code),
                            'score': avg_score,
                            'gate_passed': gate_ok,
                            'action': " | ".join(reasoning_parts)[:400],
                        })

                # Re-verify validation gate, role, blueprint, and policy inside transaction before committing verdict
                CertificationWorkflowService._assert_session_version_and_role_consistent(s_lock)
                gate_final = CertificationValidationGate.evaluate(
                    blueprint_version=s_lock.blueprint_version,
                    calibration_version='se-cal-2026.1',
                    policy_version=s_lock.policy_version,
                    review_store_path=review_store_path,
                )
                if not gate_final['approved']:
                    raise ValidationNotApprovedError(
                        "Certification evaluation blocked: human validation approval was revoked or invalid."
                    )
                passed_flag = bool(
                    overall_score >= passing_threshold
                    and critical_gates_passed
                    and gate_final['approved']
                )

                score_dec = Decimal(str(overall_score))
                AssessmentSessionService.finalize_evaluation_outcome(
                    s_lock.session_uuid,
                    overall_score=score_dec,
                    passed=passed_flag,
                )
                s_lock.refresh_from_db()

                eval_record = EvaluationResult.objects.create(
                    session=s_lock,
                    blueprint_version=s_lock.blueprint_version,
                    task_bank_version=s_lock.task_bank_version,
                    policy_version=s_lock.policy_version or CURRENT_CERT_POLICY_VERSION,
                    scoring_mode='HYBRID_CERTIFICATION',
                    weighted_total=score_dec,
                    passing_threshold=Decimal(str(passing_threshold)),
                    stage_scores={'1': s1_score, '2': s2_score, '3': s3_score},
                    critical_gates_passed=critical_gates_passed,
                    passed=passed_flag,
                    evaluator_confidence=s3_scored['ai_data']['evaluator_confidence'],
                    borderline_cross_checked=(
                        float(s_lock.blueprint.borderline_low) <= overall_score <= float(s_lock.blueprint.borderline_high)
                    ),
                    needs_human_review=False,
                    rubric_snapshot=s_lock.rubric_snapshot or [],
                    scoring_evidence={
                        'stage_1': {'weighted_total': s1_score, 'critical_gates_passed': s1_det.get('critical_gates_passed')},
                        'stage_2': {'weighted_total': s2_score, 'critical_gates_passed': s2_det.get('critical_gates_passed')},
                        'stage_3': {'weighted_total': s3_score, 'critical_gates_passed': s3_scored.get('critical_gates_passed')},
                        'validation_gate_status': gate_final['status'],
                    },
                    raw_ai_output=s3_scored['ai_data'],
                    remediation_recommendations=remediations,
                    audit_trail={
                        'engine': 'CertificationEvaluationService',
                        'policy_version': s_lock.policy_version or CURRENT_CERT_POLICY_VERSION,
                        'blueprint_version': s_lock.blueprint_version,
                        'provider': s3_scored['ai_res']['provider'],
                        'model': s3_scored['ai_res']['model'],
                        'usage': s3_scored['ai_res'].get('usage', {}),
                    },
                )

                for comp in aggregated_comps:
                    CompetencyScore.objects.create(
                        evaluation=eval_record,
                        user=user,
                        career_path=s_lock.career_path,
                        competency_code=comp['code'],
                        competency_name=comp['name'],
                        weight=Decimal(str(comp['weight'])),
                        is_critical=comp['is_critical'],
                        critical_floor=Decimal(str(comp['critical_floor'])) if comp['critical_floor'] is not None else None,
                        score=Decimal(str(comp['score'])),
                        gate_passed=comp['gate_passed'],
                        rubric_criteria_snapshot=comp['rubric_criteria_snapshot'],
                        reasoning=comp['reasoning'],
                        evidence_quotes=comp['evidence_quotes'],
                        recommended_topic_ids=comp['recommended_topic_ids'],
                    )

                cert = None
                if passed_flag and getattr(settings, 'ENABLE_CERTIFICATION_MODE', False):
                    cert, _ = CertificationCertificateService.issue_for_passed_session(
                        s_lock,
                        review_store_path=review_store_path,
                    )

                return {'status': 'EVALUATED', 'evaluation': eval_record, 'certificate': cert}
        except (ValidationNotApprovedError, InvalidStateTransitionError, EligibilityError):
            if AssessmentSession.objects.filter(
                session_uuid=session_uuid,
                status__in={'SUBMITTED', 'EVALUATING'},
            ).exists():
                AssessmentSessionService.mark_pending_evaluation(session_uuid)
            raise


class CertificationCertificateService:
    """
    Issues CAREER_READINESS credentials strictly for verified passed Certification sessions
    when ENABLE_CERTIFICATION_MODE is enabled AND Human Validation Gate is approved.
    """

    @classmethod
    def issue_for_passed_session(
        cls,
        session: AssessmentSession,
        *,
        review_store_path: Optional[Path] = None,
    ) -> Tuple[Optional[RoadmapCertificate], bool]:
        if not (getattr(settings, 'ENABLE_READINESS_ASSESSMENT', False) and getattr(settings, 'ENABLE_CERTIFICATION_MODE', False)):
            raise ValidationNotApprovedError("Certification Mode feature flag is disabled.")
        if session.mode != 'CERTIFICATION':
            raise ValidationError("Certificates can never be issued for Practice Mode sessions.")
        if session.status != 'EVALUATED' or session.passed is not True:
            raise ValidationError("Certificates require an EVALUATED passing certification session.")
        CertificationWorkflowService._assert_session_version_and_role_consistent(session)

        ev_res = getattr(session, 'evaluation_result', None)
        if not ev_res or not ev_res.passed or (ev_res.policy_version or '') != (session.policy_version or ''):
            raise ValidationError("Evaluated policy record is missing or mismatched with session policy.")

        pol_ver = session.policy_version
        gate = CertificationValidationGate.evaluate(
            blueprint_version=session.blueprint_version,
            calibration_version='se-cal-2026.1',
            policy_version=pol_ver,
            review_store_path=review_store_path,
        )
        if not gate['approved']:
            raise ValidationNotApprovedError(
                "Certificate issuance blocked: Human Validation Gate is not approved."
            )

        user = session.user
        career_path = session.career_path

        existing = RoadmapCertificate.objects.filter(
            user=user,
            career_path=career_path,
            credential_tier='CAREER_READINESS',
        ).first()
        if existing:
            return existing, False

        enrollment = UserRoadmap.objects.filter(user=user, career_path=career_path).first()
        total_topics = Topic.objects.filter(milestone__career_path=career_path).count()
        completed_count = enrollment.topic_progress.filter(is_completed=True).count() if enrollment else 0
        if (not enrollment) or total_topics == 0 or completed_count < total_topics:
            raise EligibilityError("100% roadmap completion is required before issuing a certification credential.")

        topics = Topic.objects.filter(
            milestone__career_path=career_path
        ).select_related('milestone').order_by('milestone__order', 'milestone__week_number', 'order')
        skills: List[str] = []
        seen = set()
        for t in topics:
            for s in t.get_skills_list():
                if s.lower() not in seen:
                    seen.add(s.lower())
                    skills.append(s)

        with transaction.atomic():
            existing_tx = RoadmapCertificate.objects.filter(
                user=user,
                career_path=career_path,
                credential_tier='CAREER_READINESS',
            ).first()
            if existing_tx:
                return existing_tx, False

            try:
                with transaction.atomic():
                    cert = RoadmapCertificate.objects.create(
                        certificate_id=generate_certificate_id(),
                        user=user,
                        career_path=career_path,
                        user_roadmap=enrollment,
                        credential_tier='CAREER_READINESS',
                        assessment_session=session,
                        blueprint_version=session.blueprint_version,
                        policy_version=pol_ver,
                        total_topics_completed=total_topics,
                        skills_summary=", ".join(skills),
                    )
                    return cert, True
            except IntegrityError:
                existing_after = RoadmapCertificate.objects.filter(
                    user=user,
                    career_path=career_path,
                    credential_tier='CAREER_READINESS',
                ).first()
                if existing_after:
                    return existing_after, False
                raise
