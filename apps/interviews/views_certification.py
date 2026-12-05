"""
Sprint 8 Views: Formal Career Readiness Certification Mode & Candidate Workflow.

Strictly gated behind BOTH `settings.ENABLE_READINESS_ASSESSMENT` (default False)
and `settings.ENABLE_CERTIFICATION_MODE` (default False), plus the independent
server-side Human Validation Gate (`CertificationValidationGate`).

Reuses Stage 1-3 workbenches, sanitizers, evaluators, and session state machine
with zero parallel engine duplication and strict separation from Practice Mode.
"""

from datetime import timedelta
from functools import wraps
import json

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import Http404, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.roadmaps.models import CareerPath, RoadmapCertificate
from .models import (
    AdaptiveInterviewTurn,
    AssessmentSession,
    AssessmentStageResponse,
    ReadinessUserPreference,
)
from .services.assessment_session import (
    AssessmentSessionService,
    ConcurrencyConflictError,
    CooldownActiveError,
    EligibilityError,
    InvalidStateTransitionError,
    StageLockedError,
)
from .services.blueprint_loader import BlueprintRegistryService, PILOT_ACTIVE_ROLE_SLUGS
from .services.certification import (
    CURRENT_CERT_POLICY_VERSION,
    CertificationEligibilityService,
    CertificationEvaluationService,
    CertificationWorkflowService,
    get_certification_policy,
)
from .services.certification_validation import ValidationNotApprovedError
from .services.stage3_engine import Stage3OwnershipEngine
from .views_readiness import (
    ROLE_ARCHETYPE_META,
    _build_duration_preview,
    _get_sidebar_context,
    _is_role_active_pilot,
    readiness_feature_required,
)
from .views_stage1 import _parse_stage1_post, _sanitize_findings_payload
from .views_stage2 import _sanitize_part_a_payload, _sanitize_part_b_payload


def certification_feature_required(view_func):
    """Returns 404 when ENABLE_CERTIFICATION_MODE is False."""
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not getattr(settings, 'ENABLE_CERTIFICATION_MODE', False):
            raise Http404("Career Readiness Certification Mode is not enabled.")
        return view_func(request, *args, **kwargs)
    return _wrapped


def _check_cert_session_or_403(request, session: AssessmentSession):
    if session.user_id != request.user.id:
        return HttpResponseForbidden("You do not have permission to access this certification session.")
    if session.career_path.slug not in PILOT_ACTIVE_ROLE_SLUGS:
        return HttpResponseForbidden("This career role assessment is not active.")
    if session.mode != 'CERTIFICATION' or session.practice_scope != 'FULL':
        return HttpResponseForbidden("Invalid session mode or scope for formal certification.")
    return None


@login_required
@readiness_feature_required
@certification_feature_required
def certification_overview_view(request, slug='software-engineer'):
    """
    Displays Certification Mode overview, real-time server-side eligibility checklist,
    Human Validation Gate status, active session resume, retake cooldown, and past attempts.
    """
    cp = get_object_or_404(CareerPath, slug=slug, is_active=True)
    bp = _is_role_active_pilot(cp)
    if not bp:
        ctx = _get_sidebar_context(request.user)
        ctx['career_path'] = cp
        ctx['role_meta'] = ROLE_ARCHETYPE_META.get(cp.slug, {})
        return render(request, 'interviews/readiness_role_locked.html', ctx, status=403)

    elig = CertificationEligibilityService.check_eligibility(request.user, cp)
    pref, _ = ReadinessUserPreference.objects.get_or_create(user=request.user)
    past_attempts = list(
        AssessmentSession.objects.filter(user=request.user, career_path=cp, mode='CERTIFICATION')
        .order_by('-created_at')[:10]
    )
    legacy_cert = RoadmapCertificate.objects.filter(
        user=request.user, career_path=cp, credential_tier='LEGACY_CURRICULUM', is_valid=True
    ).first()

    ctx = {
        **_get_sidebar_context(request.user),
        'career_path': cp,
        'blueprint': bp,
        'eligibility': elig,
        'policy': get_certification_policy(CURRENT_CERT_POLICY_VERSION),
        'pref': pref,
        'durations_preview': _build_duration_preview(bp, pref.extended_time_enabled),
        'past_attempts': past_attempts,
        'legacy_cert': legacy_cert,
    }
    return render(request, 'interviews/certification/overview.html', ctx)


@login_required
@readiness_feature_required
@certification_feature_required
@require_POST
def certification_start_view(request, slug='software-engineer'):
    """
    Starts or resumes a formal Certification attempt after strict server-side
    eligibility and Human Validation Gate verification.
    """
    cp = get_object_or_404(CareerPath, slug=slug, is_active=True)
    bp = _is_role_active_pilot(cp)
    if not bp:
        return HttpResponseForbidden("This career role assessment is not active.")

    accept_policy = request.POST.get('accept_policy') == 'on'
    extended_time = request.POST.get('extended_time') == 'on'

    if accept_policy:
        pref, _ = ReadinessUserPreference.objects.get_or_create(user=request.user)
        pref.extended_time_enabled = extended_time
        pref.last_consent_version = bp.version
        pref.last_consented_at = timezone.now()
        pref.save(update_fields=['extended_time_enabled', 'last_consent_version', 'last_consented_at', 'updated_at'])

    try:
        session = CertificationWorkflowService.start_certification(
            user=request.user,
            career_path=cp,
            accept_policy=accept_policy,
            extended_time=extended_time,
        )
        return redirect('interviews:cert_dispatch', session_uuid=session.session_uuid)
    except (ValidationNotApprovedError, CooldownActiveError, EligibilityError) as exc:
        elig = CertificationEligibilityService.check_eligibility(request.user, cp)
        pref, _ = ReadinessUserPreference.objects.get_or_create(user=request.user)
        ctx = {
            **_get_sidebar_context(request.user),
            'career_path': cp,
            'blueprint': bp,
            'eligibility': elig,
            'policy': get_certification_policy(CURRENT_CERT_POLICY_VERSION),
            'pref': pref,
            'durations_preview': _build_duration_preview(bp, pref.extended_time_enabled),
            'error_message': str(exc),
        }
        return render(request, 'interviews/certification/overview.html', ctx, status=403)
    except ValidationError as exc:
        elig = CertificationEligibilityService.check_eligibility(request.user, cp)
        pref, _ = ReadinessUserPreference.objects.get_or_create(user=request.user)
        ctx = {
            **_get_sidebar_context(request.user),
            'career_path': cp,
            'blueprint': bp,
            'eligibility': elig,
            'policy': get_certification_policy(CURRENT_CERT_POLICY_VERSION),
            'pref': pref,
            'durations_preview': _build_duration_preview(bp, pref.extended_time_enabled),
            'error_message': "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc),
        }
        return render(request, 'interviews/certification/overview.html', ctx, status=400)


@login_required
@readiness_feature_required
@certification_feature_required
def certification_dispatch_view(request, session_uuid):
    """Routes the candidate cleanly to their current active or terminal Certification stage."""
    session = get_object_or_404(AssessmentSession, session_uuid=session_uuid)
    denied = _check_cert_session_or_403(request, session)
    if denied:
        return denied

    if session.status == 'CREATED':
        AssessmentSessionService.accept_policy_and_start(request.user, session.session_uuid)
        session.refresh_from_db()
    if session.status == 'STAGE_1':
        return redirect('interviews:cert_stage1_workbench', session_uuid=session.session_uuid)
    if session.status == 'STAGE_2':
        return redirect('interviews:cert_stage2_workbench', session_uuid=session.session_uuid)
    if session.status == 'STAGE_3':
        return redirect('interviews:cert_stage3_workbench', session_uuid=session.session_uuid)
    if session.status == 'PAUSED_OUTAGE':
        return redirect('interviews:cert_stage3_workbench', session_uuid=session.session_uuid)
    if session.status in {'SUBMITTED', 'EVALUATING', 'PENDING_EVALUATION'}:
        return redirect('interviews:cert_evaluate', session_uuid=session.session_uuid)
    return redirect('interviews:cert_result', session_uuid=session.session_uuid)


@login_required
@readiness_feature_required
@certification_feature_required
def cert_stage1_workbench_view(request, session_uuid):
    """Reuses Stage 1 Applied Diagnosis workbench for Certification Stage 1."""
    session = get_object_or_404(AssessmentSession, session_uuid=session_uuid)
    denied = _check_cert_session_or_403(request, session)
    if denied:
        return denied

    if session.status != 'STAGE_1' or session.current_stage != 1:
        return redirect('interviews:cert_dispatch', session_uuid=session.session_uuid)

    now = timezone.now()
    if session.stage_expires_at and now > session.stage_expires_at + timedelta(seconds=30):
        AssessmentSessionService.mark_expired(session.session_uuid)
        return redirect('interviews:cert_result', session_uuid=session.session_uuid)

    stage_resp = get_object_or_404(AssessmentStageResponse, session=session, stage_number=1)
    candidate_task = BlueprintRegistryService.get_candidate_stage_context(stage_resp)
    payload = dict(stage_resp.response_payload or {})
    error_message = None

    if request.method == 'POST':
        submitted = _parse_stage1_post(request)
        payload = submitted
        if not submitted['findings'] and not submitted['test_plan'] and not submitted['overall_summary']:
            error_message = "Please log at least one defect diagnosis, test plan, or summary before advancing."
        else:
            try:
                CertificationWorkflowService.complete_stage_1(
                    user=request.user,
                    session_uuid=session.session_uuid,
                    payload=submitted,
                )
                return redirect('interviews:cert_stage2_workbench', session_uuid=session.session_uuid)
            except (InvalidStateTransitionError, StageLockedError, EligibilityError, ValidationError) as exc:
                error_message = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)

    remaining_secs = max(0, int((session.stage_expires_at - timezone.now()).total_seconds())) if session.stage_expires_at else 900

    ctx = {
        **_get_sidebar_context(request.user),
        'session': session,
        'career_path': session.career_path,
        'task': candidate_task,
        'categories': BlueprintRegistryService.CANDIDATE_ISSUE_CATEGORIES,
        'severities': BlueprintRegistryService.CANDIDATE_SEVERITY_LEVELS,
        'draft': payload,
        'draft_findings_json': json.dumps(payload.get('findings', [])),
        'remaining_seconds': remaining_secs,
        'error_message': error_message,
        'is_certification': True,
        'custom_action_url': reverse('interviews:cert_stage1_workbench', args=[session.session_uuid]),
        'custom_draft_url': reverse('interviews:cert_stage1_save_draft', args=[session.session_uuid]),
        'custom_abandon_url': reverse('interviews:cert_abandon', args=[session.session_uuid]),
    }
    return render(request, 'interviews/stage1_workbench.html', ctx, status=400 if error_message else 200)


@login_required
@readiness_feature_required
@certification_feature_required
@require_POST
def cert_stage1_save_draft_view(request, session_uuid):
    session = get_object_or_404(AssessmentSession, session_uuid=session_uuid)
    denied = _check_cert_session_or_403(request, session)
    if denied:
        return JsonResponse({'ok': False, 'error': 'Forbidden'}, status=403)
    if request.content_type and 'application/json' in request.content_type:
        try:
            body = json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, TypeError):
            return JsonResponse({'ok': False, 'error': 'Invalid JSON payload.'}, status=400)
        draft_payload = {
            'findings': _sanitize_findings_payload(body.get('findings', [])),
            'proposed_fix_code': str(body.get('proposed_fix_code', '') or '')[:12000],
            'test_plan': str(body.get('test_plan', '') or '')[:4000],
            'overall_summary': str(body.get('overall_summary', '') or '')[:2500],
        }
    else:
        draft_payload = _parse_stage1_post(request)
    try:
        sr = AssessmentSessionService.save_stage_draft(
            user=request.user,
            session_uuid=session.session_uuid,
            stage_number=1,
            payload=draft_payload,
        )
        return JsonResponse({'ok': True, 'saved_at': sr.draft_saved_at.isoformat()})
    except PermissionDenied:
        return JsonResponse({'ok': False, 'error': 'Permission denied.'}, status=403)
    except (InvalidStateTransitionError, StageLockedError, ValidationError) as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=409)


@login_required
@readiness_feature_required
@certification_feature_required
def cert_stage2_workbench_view(request, session_uuid):
    """Reuses Stage 2 Scenario & Constraint Pivot workbench for Certification Stage 2."""
    session = get_object_or_404(AssessmentSession, session_uuid=session_uuid)
    denied = _check_cert_session_or_403(request, session)
    if denied:
        return denied

    if session.status != 'STAGE_2' or session.current_stage != 2:
        return redirect('interviews:cert_dispatch', session_uuid=session.session_uuid)

    now = timezone.now()
    if session.stage_expires_at and now > session.stage_expires_at + timedelta(seconds=30):
        AssessmentSessionService.mark_expired(session.session_uuid)
        return redirect('interviews:cert_result', session_uuid=session.session_uuid)

    stage_resp = get_object_or_404(AssessmentStageResponse, session=session, stage_number=2)
    snap = stage_resp.task_snapshot or {}
    payload = dict(stage_resp.response_payload or {})
    part_a_locked = stage_resp.part_a_submitted_at is not None
    error_message = None

    if request.method == 'POST':
        phase = request.POST.get('phase', 'part_a')
        if phase == 'part_a':
            if part_a_locked:
                error_message = "Phase A baseline is already locked and cannot be modified."
            else:
                part_a_data = _sanitize_part_a_payload({
                    'initial_approach': request.POST.get('initial_approach', ''),
                    'data_and_concurrency': request.POST.get('data_and_concurrency', ''),
                    'initial_tradeoffs': request.POST.get('initial_tradeoffs', ''),
                })
                if len(part_a_data['initial_approach']) < 15:
                    error_message = "Please outline your concrete Phase A baseline architecture (>= 15 characters)."
                else:
                    try:
                        AssessmentSessionService.submit_stage_2_part_a(
                            user=request.user,
                            session_uuid=session.session_uuid,
                            part_a_payload=part_a_data,
                        )
                        return redirect('interviews:cert_stage2_workbench', session_uuid=session.session_uuid)
                    except (InvalidStateTransitionError, StageLockedError, ValidationError) as exc:
                        error_message = str(exc)
        elif phase == 'part_b':
            if not part_a_locked:
                error_message = "Submit and lock Phase A baseline before completing Phase B."
            else:
                part_b_data = _sanitize_part_b_payload({
                    'updated_approach': request.POST.get('updated_approach', ''),
                    'what_changes': request.POST.get('what_changes', ''),
                    'what_stays_unchanged': request.POST.get('what_stays_unchanged', ''),
                    'tradeoffs': request.POST.get('tradeoffs', ''),
                    'risks_and_failures': request.POST.get('risks_and_failures', ''),
                    'validation_and_testing': request.POST.get('validation_and_testing', ''),
                })
                if not part_b_data['updated_approach'] and not part_b_data['what_changes']:
                    error_message = "Please describe your adapted architecture under the Phase B requirement shift."
                else:
                    try:
                        CertificationWorkflowService.complete_stage_2(
                            user=request.user,
                            session_uuid=session.session_uuid,
                            part_b_payload=part_b_data,
                        )
                        return redirect('interviews:cert_stage3_workbench', session_uuid=session.session_uuid)
                    except (InvalidStateTransitionError, StageLockedError, ValidationError) as exc:
                        error_message = str(exc)

    stage_resp.refresh_from_db()
    candidate_task = BlueprintRegistryService.get_candidate_stage_context(stage_resp)
    remaining_secs = max(0, int((session.stage_expires_at - timezone.now()).total_seconds())) if session.stage_expires_at else 900
    ctx = {
        **_get_sidebar_context(request.user),
        'session': session,
        'career_path': session.career_path,
        'task': candidate_task,
        'phase': candidate_task.get('phase', 'PHASE_A'),
        'part_a_locked': stage_resp.part_a_submitted_at is not None,
        'part_a_submitted_at': stage_resp.part_a_submitted_at,
        'draft_a': dict(payload.get('part_a') or {}),
        'draft_b': dict(payload.get('part_b') or {}),
        'remaining_seconds': remaining_secs,
        'error_message': error_message,
        'is_certification': True,
        'custom_action_url': reverse('interviews:cert_stage2_workbench', args=[session.session_uuid]),
        'custom_draft_url': reverse('interviews:cert_stage2_save_draft', args=[session.session_uuid]),
        'custom_abandon_url': reverse('interviews:cert_abandon', args=[session.session_uuid]),
    }
    return render(request, 'interviews/stage2_workbench.html', ctx, status=400 if error_message else 200)


@login_required
@readiness_feature_required
@certification_feature_required
@require_POST
def cert_stage2_save_draft_view(request, session_uuid):
    session = get_object_or_404(AssessmentSession, session_uuid=session_uuid)
    denied = _check_cert_session_or_403(request, session)
    if denied:
        return JsonResponse({'ok': False, 'error': 'Forbidden'}, status=403)
    sr = AssessmentStageResponse.objects.filter(session=session, stage_number=2).first()
    if request.content_type and 'application/json' in request.content_type:
        try:
            body = json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, TypeError):
            return JsonResponse({'ok': False, 'error': 'Invalid JSON payload.'}, status=400)
        src = body.get('part_a', body) if (sr and sr.part_a_submitted_at is None) else body.get('part_b', body)
    else:
        src = request.POST
    payload = {}
    if sr and sr.part_a_submitted_at is None:
        payload['part_a'] = _sanitize_part_a_payload({
            'initial_approach': src.get('initial_approach', ''),
            'data_and_concurrency': src.get('data_and_concurrency', ''),
            'initial_tradeoffs': src.get('initial_tradeoffs', ''),
        })
    else:
        payload['part_b'] = _sanitize_part_b_payload({
            'updated_approach': src.get('updated_approach', ''),
            'what_changes': src.get('what_changes', ''),
            'what_stays_unchanged': src.get('what_stays_unchanged', ''),
            'tradeoffs': src.get('tradeoffs', ''),
            'risks_and_failures': src.get('risks_and_failures', ''),
            'validation_and_testing': src.get('validation_and_testing', ''),
        })
    try:
        saved = AssessmentSessionService.save_stage_draft(
            user=request.user,
            session_uuid=session.session_uuid,
            stage_number=2,
            payload=payload,
        )
        return JsonResponse({'ok': True, 'saved_at': saved.draft_saved_at.isoformat()})
    except PermissionDenied:
        return JsonResponse({'ok': False, 'error': 'Permission denied.'}, status=403)
    except (InvalidStateTransitionError, StageLockedError, ValidationError) as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=409)


@login_required
@readiness_feature_required
@certification_feature_required
def cert_stage3_workbench_view(request, session_uuid):
    """Reuses Stage 3 Adaptive Ownership Defense workbench for Certification Stage 3."""
    session = get_object_or_404(AssessmentSession, session_uuid=session_uuid)
    denied = _check_cert_session_or_403(request, session)
    if denied:
        return denied

    if session.status in {'SUBMITTED', 'EVALUATING', 'PENDING_EVALUATION'}:
        return redirect('interviews:cert_evaluate', session_uuid=session.session_uuid)
    if session.status not in {'STAGE_3', 'PAUSED_OUTAGE'}:
        return redirect('interviews:cert_dispatch', session_uuid=session.session_uuid)

    now = timezone.now()
    if session.status == 'STAGE_3' and session.stage_expires_at and now > session.stage_expires_at + timedelta(seconds=30):
        AssessmentSessionService.mark_expired(session.session_uuid)
        return redirect('interviews:cert_result', session_uuid=session.session_uuid)

    if session.status == 'STAGE_3':
        Stage3OwnershipEngine.ensure_initial_turn(session)
    stage_resp = get_object_or_404(AssessmentStageResponse, session=session, stage_number=3)
    min_turns, max_turns = Stage3OwnershipEngine.get_turn_bounds(session)
    error_message = None
    status_code = 200

    if request.method == 'POST':
        action = (request.POST.get('action') or 'submit_turn').strip()
        if session.status in {'PAUSED_OUTAGE', 'PENDING_EVALUATION', 'EVALUATING'}:
            error_message = "Use Resume Session or Retry Evaluation to continue safely."
            status_code = 409
        elif action in {'complete_stage3', 'complete_eval'}:
            return redirect('interviews:cert_evaluate', session_uuid=session.session_uuid)
        else:
            turn_num = request.POST.get('turn_number')
            reply_text = request.POST.get('candidate_reply') or request.POST.get('reply_text', '')
            try:
                res = Stage3OwnershipEngine.submit_turn_reply(
                    user=request.user,
                    session_uuid=session.session_uuid,
                    turn_number=int(turn_num),
                    reply_text=reply_text,
                )
                if res['status'] == 'READY_FOR_COMPLETION':
                    try:
                        ev_res = CertificationEvaluationService.evaluate_session(
                            user=request.user,
                            session_uuid=session.session_uuid,
                        )
                        if ev_res['status'] == 'PENDING_EVALUATION':
                            return redirect('interviews:cert_evaluate', session_uuid=session.session_uuid)
                        return redirect('interviews:cert_result', session_uuid=session.session_uuid)
                    except (ValidationNotApprovedError, ConcurrencyConflictError):
                        return redirect('interviews:cert_evaluate', session_uuid=session.session_uuid)
                return redirect('interviews:cert_stage3_workbench', session_uuid=session.session_uuid)
            except (InvalidStateTransitionError, StageLockedError, ValidationError, ValueError, TypeError) as exc:
                error_message = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)
                status_code = 400

    session.refresh_from_db()
    turns = list(AdaptiveInterviewTurn.objects.filter(session=session).order_by('turn_number'))
    answered_turns = [t for t in turns if t.replied_at is not None]
    open_turn = next((t for t in turns if t.replied_at is None), None)
    ready_for_completion = (
        session.status == 'STAGE_3'
        and open_turn is None
        and len(answered_turns) >= min_turns
    )
    timer_anchor = session.paused_at if (session.status == 'PAUSED_OUTAGE' and session.paused_at) else timezone.now()
    remaining_secs = max(0, int((session.stage_expires_at - timer_anchor).total_seconds())) if session.stage_expires_at else 720
    drafts = dict((stage_resp.response_payload or {}).get('turn_drafts') or {})
    draft_text = drafts.get(str(open_turn.turn_number), '') if open_turn else ''
    quota = AssessmentSessionService.check_practice_daily_quota(request.user)
    candidate_task = BlueprintRegistryService.get_candidate_stage_context(stage_resp)
    safe_turns = [
        {
            'turn_number': t.turn_number,
            'interviewer_prompt': t.interviewer_prompt,
            'probe_type_label': str((t.turn_analysis or {}).get('probe_type', 'OWNERSHIP')).replace('_', ' ').title(),
            'candidate_reply': t.candidate_reply,
            'replied_at': t.replied_at,
            'is_answered': t.replied_at is not None,
        }
        for t in turns
    ]
    prior_context = (turns[0].context_summary_used if turns else '') or ''

    ctx = {
        **_get_sidebar_context(request.user),
        'session': session,
        'career_path': session.career_path,
        'task': candidate_task,
        'turns': safe_turns,
        'active_turn': open_turn,
        'answered_count': len(answered_turns),
        'min_turns': min_turns,
        'max_turns': max_turns,
        'ready_for_completion': ready_for_completion,
        'is_paused_outage': session.status == 'PAUSED_OUTAGE',
        'is_pending_eval': session.status == 'PENDING_EVALUATION',
        'remaining_seconds': remaining_secs,
        'draft_text': draft_text,
        'prior_context': prior_context,
        'quota': quota,
        'error_message': error_message,
        'is_certification': True,
        'custom_action_url': reverse('interviews:cert_stage3_workbench', args=[session.session_uuid]),
        'custom_draft_url': reverse('interviews:cert_stage3_save_draft', args=[session.session_uuid]),
        'custom_abandon_url': reverse('interviews:cert_abandon', args=[session.session_uuid]),
        'custom_resume_url': reverse('interviews:cert_stage3_resume', args=[session.session_uuid]),
        'custom_retry_eval_url': reverse('interviews:cert_evaluate', args=[session.session_uuid]),
    }
    return render(request, 'interviews/stage3_workbench.html', ctx, status=status_code)


@login_required
@readiness_feature_required
@certification_feature_required
@require_POST
def cert_stage3_save_draft_view(request, session_uuid):
    session = get_object_or_404(AssessmentSession, session_uuid=session_uuid)
    denied = _check_cert_session_or_403(request, session)
    if denied:
        return JsonResponse({'ok': False, 'error': 'Forbidden'}, status=403)
    if request.content_type and 'application/json' in request.content_type:
        try:
            body = json.loads(request.body.decode('utf-8') or '{}')
        except (ValueError, TypeError):
            return JsonResponse({'ok': False, 'error': 'Invalid JSON payload.'}, status=400)
        turn_num = str(body.get('turn_number', '')).strip()
        reply_text = str(body.get('candidate_reply', '') or body.get('reply_text', '') or '')[:Stage3OwnershipEngine.MAX_REPLY_CHARS]
    else:
        turn_num = str(request.POST.get('turn_number', '1')).strip()
        reply_text = str(request.POST.get('candidate_reply', '') or request.POST.get('reply_text', '') or '')[:Stage3OwnershipEngine.MAX_REPLY_CHARS]
    if not turn_num.isdigit():
        return JsonResponse({'ok': False, 'error': 'Invalid turn number.'}, status=400)
    sr = AssessmentStageResponse.objects.filter(session=session, stage_number=3).first()
    existing_drafts = dict(((sr.response_payload if sr else {}) or {}).get('turn_drafts') or {})
    existing_drafts[turn_num] = reply_text
    try:
        saved = AssessmentSessionService.save_stage_draft(
            user=request.user,
            session_uuid=session.session_uuid,
            stage_number=3,
            payload={'turn_drafts': existing_drafts},
        )
        return JsonResponse({'ok': True, 'saved_at': saved.draft_saved_at.isoformat()})
    except PermissionDenied:
        return JsonResponse({'ok': False, 'error': 'Permission denied.'}, status=403)
    except (InvalidStateTransitionError, StageLockedError, ValidationError) as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=409)


@login_required
@readiness_feature_required
@certification_feature_required
@require_POST
def cert_stage3_resume_view(request, session_uuid):
    session = get_object_or_404(AssessmentSession, session_uuid=session_uuid)
    denied = _check_cert_session_or_403(request, session)
    if denied:
        return denied
    try:
        Stage3OwnershipEngine.resume_from_outage_and_recover(user=request.user, session_uuid=session.session_uuid)
    except (InvalidStateTransitionError, ValidationError):
        pass
    return redirect('interviews:cert_stage3_workbench', session_uuid=session.session_uuid)


@login_required
@readiness_feature_required
@certification_feature_required
def cert_evaluate_view(request, session_uuid):
    """
    Executes or displays processing/pending-outage status for formal Certification evaluation.
    Enforces Human Validation Gate strictly before committing formal pass/fail or certificates.
    """
    session = get_object_or_404(AssessmentSession, session_uuid=session_uuid)
    denied = _check_cert_session_or_403(request, session)
    if denied:
        return denied

    if session.status == 'EVALUATED':
        return redirect('interviews:cert_result', session_uuid=session.session_uuid)

    error_message = None
    validation_blocked = False
    if request.method == 'POST' or session.status == 'SUBMITTED':
        try:
            ev_res = CertificationEvaluationService.evaluate_session(
                user=request.user,
                session_uuid=session.session_uuid,
            )
            if ev_res['status'] == 'EVALUATED':
                return redirect('interviews:cert_result', session_uuid=session.session_uuid)
        except ValidationNotApprovedError as exc:
            validation_blocked = True
            error_message = str(exc)
        except ConcurrencyConflictError:
            error_message = "Final evaluation is already in progress. Refresh shortly to view results."
        except (InvalidStateTransitionError, EligibilityError, ValidationError) as exc:
            error_message = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)

    session.refresh_from_db()
    ctx = {
        **_get_sidebar_context(request.user),
        'session': session,
        'career_path': session.career_path,
        'validation_blocked': validation_blocked,
        'error_message': error_message,
    }
    status_code = 403 if validation_blocked else 200
    return render(request, 'interviews/certification/processing.html', ctx, status=status_code)


@login_required
@readiness_feature_required
@certification_feature_required
@require_POST
def cert_abandon_view(request, session_uuid):
    session = get_object_or_404(AssessmentSession, session_uuid=session_uuid)
    denied = _check_cert_session_or_403(request, session)
    if denied:
        return denied
    try:
        CertificationWorkflowService.abandon_certification(request.user, session.session_uuid)
    except (InvalidStateTransitionError, ValidationError):
        pass
    return redirect('interviews:cert_result', session_uuid=session.session_uuid)


@login_required
@readiness_feature_required
@certification_feature_required
def cert_result_view(request, session_uuid):
    """Displays Certification result, retake cooldown countdown, and certificate status."""
    session = get_object_or_404(AssessmentSession, session_uuid=session_uuid)
    denied = _check_cert_session_or_403(request, session)
    if denied:
        return denied

    if session.status in {'STAGE_1', 'STAGE_2', 'STAGE_3', 'PAUSED_OUTAGE'}:
        return redirect('interviews:cert_dispatch', session_uuid=session.session_uuid)
    if session.status in {'SUBMITTED', 'EVALUATING', 'PENDING_EVALUATION'}:
        return redirect('interviews:cert_evaluate', session_uuid=session.session_uuid)

    evaluation = getattr(session, 'evaluation_result', None)
    comp_scores = list(evaluation.competency_scores.order_by('-weight', 'competency_code')) if evaluation else []
    cert = RoadmapCertificate.objects.filter(
        assessment_session=session,
        credential_tier='CAREER_READINESS',
    ).first()
    elig = CertificationEligibilityService.check_eligibility(request.user, session.career_path)

    ctx = {
        **_get_sidebar_context(request.user),
        'session': session,
        'career_path': session.career_path,
        'evaluation': evaluation,
        'competency_scores': comp_scores,
        'certificate': cert,
        'eligibility': elig,
        'is_terminal_non_eval': session.status in {'EXPIRED', 'CANCELLED'},
    }
    return render(request, 'interviews/certification/result.html', ctx)
