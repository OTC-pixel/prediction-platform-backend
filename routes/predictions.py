from flask import Blueprint, request, jsonify
from services.predictions import (
    submit_matchday_predictions, get_user_predictions,
    get_predictions_by_matchday, update_fixture_result,
    evaluate_predictions, process_and_evaluate_latest_matchday,
    get_final_round_results, get_user_matchday_performance,
    get_latest_completed_user_predictions, get_previous_matchday_performance,
    get_ai_suggested_predictions
)
from utils.token import token_required, role_required
from utils.errors import server_error
from services.treasurer import get_user_eligibility
from services.matchday_members import get_matchday_members_predictions

predictions_bp = Blueprint("predictions", __name__)


def _forbidden_unless_self_or_admin(target_user_id):
    """
    Any endpoint that returns one user's predictions/performance is gated
    to that user themselves or an admin -- previously anyone with zero
    auth could read any user_id's data (and, worse, submit predictions on
    their behalf). Returns a Flask response to return early, or None if
    the request may proceed.
    """
    requester = getattr(request, "user", {}) or {}
    if requester.get("is_admin"):
        return None
    if requester.get("user_id") == target_user_id:
        return None
    return jsonify({"message": "Forbidden"}), 403


# --- Submit predictions ---
@predictions_bp.route("/submit-matchday-predictions", methods=["POST", "OPTIONS"])
@token_required
def submit_predictions():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    data = request.get_json(silent=True) or {}
    predictions = data.get("predictions")

    # user_id is bound to the authenticated token, never trusted from the
    # request body -- previously a logged-in user could submit predictions
    # for any other user_id just by putting it in the payload.
    user_id = request.user.get("user_id")

    if not user_id or not predictions:
        return jsonify({"message": "Missing user_id or predictions"}), 400
    if not isinstance(predictions, list) or not predictions:
        return jsonify({"message": "Invalid predictions format"}), 400

    try:
        ok, msg = submit_matchday_predictions(user_id, predictions)
        if ok:
            return jsonify({"message": "Predictions submitted"}), 201
        return jsonify({"message": msg or "Submission failed"}), 400
    except Exception as e:
        print("Server error in submit_predictions:", e)
        return server_error(e, "complete the request")


# --- Get user's predictions ---
@predictions_bp.route("/user-predictions/<int:user_id>", methods=["GET", "OPTIONS"])
@token_required
def user_predictions(user_id):
    if request.method == "OPTIONS":
        return jsonify({}), 200
    forbidden = _forbidden_unless_self_or_admin(user_id)
    if forbidden:
        return forbidden
    try:
        result = get_user_predictions(user_id)
        return jsonify(result), 200
    except Exception as e:
        print("Error in user_predictions:", e)
        return server_error(e, "fetch predictions")


# --- Get predictions by matchday (admin-only: exposes everyone's picks) ---
@predictions_bp.route("/predictions-by-matchday/<int:matchday>", methods=["GET", "OPTIONS"])
@role_required("admin")
def predictions_by_matchday(matchday):
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        result = get_predictions_by_matchday(matchday)
        return jsonify(result), 200
    except Exception as e:
        print("Error in predictions_by_matchday:", e)
        return server_error(e, "fetch predictions")


# --- AI-suggested predictions (fill-only, never submits) ---
@predictions_bp.route("/ai-suggest-predictions/<int:matchday>", methods=["GET", "OPTIONS"])
@token_required
def ai_suggest_predictions(matchday):
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        # Same gate as submitting: a member locked for an unpaid commitment fee
        # can't use anything prediction-related, suggestions included.
        eligibility = get_user_eligibility(request.user.get('user_id'))
        if not eligibility['eligible']:
            return jsonify({"message": eligibility['reason'], "suggestions": []}), 403
        suggestions = get_ai_suggested_predictions(matchday)
        return jsonify({"matchday": matchday, "suggestions": suggestions}), 200
    except Exception as e:
        print("Error in ai_suggest_predictions:", e)
        return server_error(e, "generate suggestions")


# --- Post fixture result & evaluate (admin only) ---
@predictions_bp.route("/post-result", methods=["POST", "OPTIONS"])
@role_required("admin")
def post_result():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    data = request.get_json(silent=True) or {}
    fixture_id = data.get("fixture_id")
    actual_result = data.get("actual_result")

    if not fixture_id or actual_result is None:
        return jsonify({"message": "Missing fixture_id or actual_result"}), 400

    try:
        if update_fixture_result(fixture_id, actual_result):
            evaluate_predictions(fixture_id)
            return jsonify({"message": "Result posted and predictions evaluated"}), 200
        return jsonify({"message": "Failed to post result"}), 400
    except Exception as e:
        print("Error in post_result:", e)
        return server_error(e, "post result")


# --- Admin: process latest matchday ---
@predictions_bp.route("/admin/process-latest-matchday", methods=["POST", "OPTIONS"])
@role_required("admin")
def process_latest_matchday():
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        process_and_evaluate_latest_matchday()
        return jsonify({"message": "Processing triggered"}), 200
    except Exception as e:
        print("Error in process_latest_matchday:", e)
        return server_error(e, "process matchday")


# --- Admin: force-check any fixtures whose result may now be available ---
# (the per-fixture incremental path -- normally runs hourly via the
# scheduler; this lets an admin trigger it on demand, e.g. right after
# watching a match finish, without waiting for the next scheduled run.)
@predictions_bp.route("/admin/process-pending-results", methods=["POST", "OPTIONS"])
@role_required("admin")
def process_pending_results_route():
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        from services.collect_results import process_pending_results
        process_pending_results()
        return jsonify({"message": "Pending results check triggered"}), 200
    except Exception as e:
        print("Error in process_pending_results_route:", e)
        return server_error(e, "process pending results")


# --- Final round results (public standings, read-only) ---
@predictions_bp.route("/results/final-round", methods=["GET", "OPTIONS"])
def final_round_results():
    if request.method == "OPTIONS":
        return jsonify({}), 200
    try:
        result = get_final_round_results()
        return jsonify(result), 200
    except Exception as e:
        print("Error in final_round_results:", e)
        return server_error(e, "fetch results")


# --- User performance by matchday ---
@predictions_bp.route("/user-matchday-predictions/<int:user_id>/<int:matchday>", methods=["GET", "OPTIONS"])
@token_required
def user_matchday_performance(user_id, matchday):
    if request.method == "OPTIONS":
        return jsonify({}), 200
    forbidden = _forbidden_unless_self_or_admin(user_id)
    if forbidden:
        return forbidden
    try:
        result = get_user_matchday_performance(user_id, matchday)
        return jsonify(result), 200
    except Exception as e:
        print("Error in user_matchday_performance:", e)
        return server_error(e, "fetch performance")


# --- Latest completed matchday predictions ---
@predictions_bp.route("/user-latest-matchday-predictions/<int:user_id>", methods=["GET", "OPTIONS"])
@token_required
def latest_matchday_predictions(user_id):
    if request.method == "OPTIONS":
        return jsonify({}), 200
    forbidden = _forbidden_unless_self_or_admin(user_id)
    if forbidden:
        return forbidden
    try:
        result = get_latest_completed_user_predictions(user_id)
        return jsonify(result), 200
    except Exception as e:
        print("Error in latest_matchday_predictions:", e)
        return server_error(e, "fetch latest predictions")


# --- Previous matchday performance ---
@predictions_bp.route("/user/previous-matchday", methods=["GET", "OPTIONS"])
@token_required
def previous_matchday():
    if request.method == "OPTIONS":
        return jsonify({}), 200

    user_id = request.args.get("user_id", type=int)
    if not user_id:
        return jsonify({"error": "Missing user_id"}), 400
    forbidden = _forbidden_unless_self_or_admin(user_id)
    if forbidden:
        return forbidden

    try:
        result = get_previous_matchday_performance(user_id)
        return jsonify(result or {}), 200
    except Exception as e:
        print("Error in previous_matchday:", e)
        return server_error(e, "fetch previous matchday performance")


# --- Other members' predictions for a matchday (only once it has closed) ---
@predictions_bp.route("/matchday/<int:matchday>/members", methods=["GET", "OPTIONS"])
@token_required
def matchday_members_predictions(matchday):
    if request.method == "OPTIONS":
        return jsonify({}), 200
    viewer_id = request.user.get("user_id")
    try:
        # Same gate as the rest of the prediction pages: a member locked for
        # an unpaid commitment fee can't use anything prediction-related.
        eligibility = get_user_eligibility(viewer_id)
        if not eligibility["eligible"]:
            return jsonify({"message": eligibility["reason"]}), 403
        # While the matchday is still open this returns closed=false and NO
        # predictions -- the hiding happens here, not in the page.
        return jsonify(get_matchday_members_predictions(matchday, viewer_id)), 200
    except Exception as e:
        print("Error in matchday_members_predictions:", e)
        return server_error(e, "fetch other members' predictions")
