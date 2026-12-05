"""
Staff-Only Internal Calibration Review, Adjudication & Agreement Report Views.

Strictly isolated from ordinary candidates (`is_staff=True` -> else HTTP 403) and
behind `ENABLE_READINESS_ASSESSMENT` (404 when disabled). Never leaks automated
evaluator scores or peer ratings into the initial blind review view, and never
creates candidate AssessmentSessions, AI quota logs, or certificates.
"""

from functools import wraps
from typing import Any, Dict

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_http_methods

from .services.calibration import CalibrationRunner
from .services.calibration_review import (
    CalibrationReviewService,
    VALID_RUBRIC_ACTIONS,
)
from .views_readiness import _get_sidebar_context, readiness_feature_required


def staff_reviewer_required(view_func):
    """Requires an active internal staff reviewer; returns HTTP 403 for ordinary candidates."""
    @wraps(view_func)
    def _wrapped(request, *args, **kwargs):
        if not (request.user.is_active and request.user.is_staff):
            raise PermissionDenied("Internal staff permissions are required to access calibration review.")
        return view_func(request, *args, **kwargs)
    return _wrapped


def _parse_review_post(request, weights: Dict[str, float]) -> Dict[str, Any]:
    comp_scores = {}
    for code in weights:
        raw_val = request.POST.get(f'comp_{code}', '').strip()
        if raw_val != '':
            comp_scores[code] = raw_val
    return {
        'competency_scores': comp_scores,
        'overall_score': request.POST.get('overall_score', '').strip(),
        'critical_gate_passed': request.POST.get('critical_gate_passed', '').strip(),
        'accepted_alternative': request.POST.get('accepted_alternative') == 'on',
        'alternative_notes': request.POST.get('alternative_notes', '').strip(),
        'confidence': request.POST.get('confidence', '0.85').strip(),
        'justification': request.POST.get('justification', '').strip(),
        'is_outage_case': request.POST.get('is_outage_case') == 'on',
        'rubric_action': request.POST.get('rubric_action', 'NO_CHANGE').strip(),
    }


@login_required
@readiness_feature_required
@staff_reviewer_required
@require_http_methods(['GET'])
def calibration_queue_view(request):
    """Lists all golden-set cases with blind review progress and adjudication flags."""
    stage_filter = request.GET.get('stage', '').strip()
    status_filter = request.GET.get('status', '').strip()

    ds = CalibrationReviewService.load_dataset()
    ledger = CalibrationReviewService.load_ledger()
    case_map = ledger.get('cases', {})

    rows = []
    counts = {
        'TOTAL': 0,
        'PROVISIONAL': 0,
        'AWAITING_SECOND_REVIEW': 0,
        'NEEDS_ADJUDICATION': 0,
        'HUMAN_REVIEWED': 0,
    }

    for case in ds.get('cases', []):
        cid = case['case_id']
        rec = case_map.get(cid) or {}
        eff_status = rec.get('status') or case.get('review_status', 'PROVISIONAL')
        counts['TOTAL'] += 1
        counts[eff_status] = counts.get(eff_status, 0) + 1

        reviews = rec.get('independent_reviews') or []
        i_reviewed = any(int(r['reviewer_user_id']) == int(request.user.id) for r in reviews)

        if stage_filter and str(case['stage']) != stage_filter:
            continue
        if status_filter and eff_status != status_filter:
            continue

        rows.append({
            'case_id': cid,
            'title': case['title'],
            'stage': case['stage'],
            'bundle_id': case['bundle_id'],
            'category': case.get('category'),
            'difficulty_tier': case.get('difficulty_tier', 'STANDARD'),
            'status': eff_status,
            'review_count': len(reviews),
            'i_reviewed': i_reviewed,
            'disagreement': rec.get('disagreement_details'),
            'final_human': rec.get('final_human_reference'),
        })

    context = {
        **_get_sidebar_context(request.user),
        'calibration_version': ds.get('calibration_version'),
        'blueprint_version': ds.get('blueprint_version'),
        'counts': counts,
        'rows': rows,
        'stage_filter': stage_filter,
        'status_filter': status_filter,
    }
    return render(request, 'interviews/calibration/review_queue.html', context)


@login_required
@readiness_feature_required
@staff_reviewer_required
@require_http_methods(['GET', 'POST'])
def calibration_review_case_view(request, case_id: str):
    """
    Blind independent scoring view for staff reviewers.
    Automated scores and peer reviews stay strictly hidden before submission.
    """
    try:
        blind_ctx = CalibrationReviewService.get_blind_case_context(case_id, request.user)
    except ValidationError as exc:
        messages.error(request, str(exc))
        return redirect('interviews:calibration_queue')

    error_msg = None
    if request.method == 'POST':
        payload = _parse_review_post(request, blind_ctx['competency_weights'])
        try:
            rec = CalibrationReviewService.submit_independent_review(
                case_id,
                request.user,
                payload,
            )
            messages.success(
                request,
                f"Blind review saved for {case_id}. Current status: {rec['status']}.",
            )
            return redirect('interviews:calibration_review_case', case_id=case_id)
        except ValidationError as exc:
            error_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)
            blind_ctx = CalibrationReviewService.get_blind_case_context(case_id, request.user)

    context = {
        **_get_sidebar_context(request.user),
        **blind_ctx,
        'error_msg': error_msg,
        'is_outage_fixture': bool((blind_ctx['case']['candidate_response'] or {}).get('simulate_outage')),
    }
    return render(request, 'interviews/calibration/review_case.html', context)


@login_required
@readiness_feature_required
@staff_reviewer_required
@require_http_methods(['GET', 'POST'])
def calibration_adjudicate_case_view(request, case_id: str):
    """
    Side-by-side adjudication view for flagged disagreements or post-review inspection.
    """
    ds = CalibrationReviewService.load_dataset()
    case = next((c for c in ds.get('cases', []) if c['case_id'] == case_id), None)
    if not case:
        messages.error(request, f"Calibration case '{case_id}' not found.")
        return redirect('interviews:calibration_queue')

    ledger = CalibrationReviewService.load_ledger()
    rec = ledger.get('cases', {}).get(case_id)
    if not rec or len(rec.get('independent_reviews', [])) < 2:
        messages.warning(request, f"Case {case_id} requires 2 blind independent reviews before adjudication.")
        return redirect('interviews:calibration_queue')

    blind_ctx = CalibrationReviewService.get_blind_case_context(case_id, request.user)
    suite_report = CalibrationRunner.run_suite()
    auto_row = next((r for r in suite_report['case_results'] if r['case_id'] == case_id), None)

    error_msg = None
    if request.method == 'POST':
        payload = _parse_review_post(request, blind_ctx['competency_weights'])
        try:
            CalibrationReviewService.adjudicate_case(case_id, request.user, payload)
            messages.success(request, f"Adjudication recorded cleanly for {case_id} (HUMAN_REVIEWED).")
            return redirect('interviews:calibration_adjudicate_case', case_id=case_id)
        except ValidationError as exc:
            error_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)

    context = {
        **_get_sidebar_context(request.user),
        **blind_ctx,
        'record': rec,
        'auto_row': auto_row,
        'rubric_actions': sorted(VALID_RUBRIC_ACTIONS),
        'error_msg': error_msg,
        'is_outage_fixture': bool((case.get('candidate_response') or {}).get('simulate_outage')),
    }
    return render(request, 'interviews/calibration/adjudicate_case.html', context)


@login_required
@readiness_feature_required
@staff_reviewer_required
@require_http_methods(['GET'])
def calibration_agreement_report_view(request):
    """Displays reproducible evaluator-vs-human and inter-rater agreement metrics."""
    report = CalibrationRunner.run_suite()
    if request.GET.get('format') == 'json':
        return JsonResponse(report, json_dumps_params={'indent': 2})

    ledger = CalibrationReviewService.load_ledger()
    context = {
        **_get_sidebar_context(request.user),
        'report': report,
        'metrics': report['human_agreement_metrics'],
        'recent_audit_events': list(reversed(ledger.get('audit_log', [])[-20:])),
    }
    return render(request, 'interviews/calibration/agreement_report.html', context)


@login_required
@readiness_feature_required
@staff_reviewer_required
@require_http_methods(['GET', 'POST'])
def calibration_validation_gate_view(request):
    """
    Staff-only Validation Gate status & project-owner approval audit interface.
    Approval is refused server-side unless all empirical human-review criteria pass.
    """
    from .services.certification import CURRENT_CERT_POLICY_VERSION
    from .services.certification_validation import CertificationValidationGate

    error_msg = None
    if request.method == 'POST':
        action = request.POST.get('action', '').strip()
        try:
            if action == 'approve':
                CertificationValidationGate.approve_validation(
                    request.user,
                    blueprint_version='se-bp-2026.1',
                    calibration_version='se-cal-2026.1',
                    policy_version=CURRENT_CERT_POLICY_VERSION,
                    notes=request.POST.get('approval_notes', ''),
                )
                messages.success(request, "Certification validation gate approved cleanly.")
                return redirect('interviews:calibration_validation_gate')
            elif action == 'revoke':
                count = CertificationValidationGate.revoke_validation(
                    request.user,
                    reason=request.POST.get('revocation_reason', 'Revoked by reviewer'),
                )
                messages.warning(request, f"Revoked {count} active validation approval(s).")
                return redirect('interviews:calibration_validation_gate')
        except ValidationError as exc:
            error_msg = "; ".join(exc.messages) if hasattr(exc, 'messages') else str(exc)

    gate = CertificationValidationGate.evaluate(
        blueprint_version='se-bp-2026.1',
        calibration_version='se-cal-2026.1',
        policy_version=CURRENT_CERT_POLICY_VERSION,
    )
    context = {
        **_get_sidebar_context(request.user),
        'gate': gate,
        'error_msg': error_msg,
    }
    status_code = 400 if error_msg else 200
    return render(request, 'interviews/calibration/validation_gate.html', context, status=status_code)
