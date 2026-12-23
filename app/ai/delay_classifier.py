"""Deterministic delay classification from persisted operational evidence."""
from __future__ import annotations

from datetime import datetime, timezone

from app.config import settings


def _parse(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return result if result.tzinfo else result.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def classify_delay_facts(*, order: dict, timeline: dict, offers: list[dict],
                         location: dict, eta: dict,
                         now: datetime | None = None) -> dict:
    """Return a threshold-based reason and the exact evidence used for it."""
    now = now or datetime.now(timezone.utc)
    timestamps = timeline.get("timestamps", {})
    status = order.get("status")
    created = _parse(order.get("created_at"))
    accepted = _parse(timestamps.get("accepted_at"))
    ready = _parse(timestamps.get("ready_at"))
    assigned = _parse(timestamps.get("rider_assigned_at"))
    picked_up = _parse(timestamps.get("picked_up_at"))
    age_created = max(0, (now - created).total_seconds()) if created else None
    active_offers = [offer for offer in offers if offer.get("state") == "PENDING"]
    expired_offers = [offer for offer in offers if offer.get("state") == "EXPIRED"]
    evidence: list[dict] = []
    reason = "UNKNOWN"
    explanation = "There is not enough operational evidence to identify a delay."

    def stage(code: str, message: str, detail: dict) -> None:
        nonlocal reason, explanation
        reason, explanation = code, message
        evidence.append(detail)

    if status in {"DELIVERED", "CANCELLED"}:
        reason = "ON_TRACK"
        explanation = f"The order is {status.lower()} and has no active delivery delay."
        evidence.append({"status": status})
    elif not order.get("payment_succeeded"):
        if age_created is not None and age_created >= settings.payment_delay_threshold_seconds:
            stage("PAYMENT_PENDING", "Payment has remained unconfirmed beyond the configured threshold.",
                  {"created_at": order.get("created_at"), "age_seconds": int(age_created),
                   "threshold_seconds": settings.payment_delay_threshold_seconds})
        elif age_created is not None:
            reason = "ON_TRACK"
            explanation = "Payment is pending, but its configured delay threshold has not elapsed."
            evidence.append({"payment_status": "PENDING", "age_seconds": int(age_created),
                             "threshold_seconds": settings.payment_delay_threshold_seconds})
    elif status == "PLACED":
        if age_created is not None and age_created >= settings.restaurant_acceptance_delay_seconds:
            stage("RESTAURANT_ACCEPTANCE_DELAY", "The restaurant has not accepted the paid order within the configured threshold.",
                  {"created_at": order.get("created_at"), "age_seconds": int(age_created),
                   "threshold_seconds": settings.restaurant_acceptance_delay_seconds})
        elif age_created is not None:
            reason = "ON_TRACK"
            explanation = "The paid order is awaiting restaurant acceptance within the configured threshold."
            evidence.append({"status": status, "age_seconds": int(age_created),
                             "threshold_seconds": settings.restaurant_acceptance_delay_seconds})
    elif status == "ACCEPTED":
        age = max(0, (now - accepted).total_seconds()) if accepted else None
        if age is None:
            reason = "UNKNOWN"
            explanation = "The status history does not contain a restaurant acceptance timestamp."
        elif age >= settings.preparation_delay_threshold_seconds:
            stage("RESTAURANT_PREPARATION_DELAY", "The accepted order has not become ready within the configured preparation threshold.",
                  {"accepted_at": timestamps.get("accepted_at"), "age_seconds": int(age),
                   "threshold_seconds": settings.preparation_delay_threshold_seconds})
        else:
            reason = "ON_TRACK"
            explanation = "The restaurant is preparing the order within the configured threshold."
            evidence.append({"accepted_at": timestamps.get("accepted_at"), "age_seconds": int(age),
                             "threshold_seconds": settings.preparation_delay_threshold_seconds})
    elif status == "READY":
        if expired_offers and not order.get("rider_id"):
            last_expired = expired_offers[-1]
            stage("OFFER_TIMEOUT", "At least one rider offer expired without an accepted assignment.",
                  {"expired_offer_count": len(expired_offers),
                   "latest_expiry_at": last_expired.get("expires_at"),
                   "latest_resolution_reason": last_expired.get("resolution_reason")})
        elif order.get("rider_id") and assigned:
            age = max(0, (now - assigned).total_seconds())
            offline_classified = False
            if location.get("offline_event_at"):
                stage("RIDER_OFFLINE", "The dispatch worker recorded the assigned rider going offline.",
                      {"offline_event_at": location.get("offline_event_at")})
                offline_classified = True
            if not location.get("fresh") and location.get("last_seen_at"):
                seen = _parse(location.get("last_seen_at"))
                offline_age = max(0, (now - seen).total_seconds()) if seen else 0
                if offline_age >= settings.location_offline_seconds:
                    stage("RIDER_OFFLINE", "The assigned rider's last recorded location is older than the online threshold.",
                          {"last_seen_at": location.get("last_seen_at"),
                           "age_seconds": int(offline_age),
                           "threshold_seconds": settings.location_offline_seconds})
                    offline_classified = True
            if offline_classified:
                pass
            elif age >= settings.pickup_delay_threshold_seconds:
                stage("PICKUP_DELAY", "A rider is assigned, but pickup has not occurred within the configured threshold.",
                      {"assigned_at": timestamps.get("rider_assigned_at"), "age_seconds": int(age),
                       "threshold_seconds": settings.pickup_delay_threshold_seconds})
            else:
                reason = "ON_TRACK"
                explanation = "The order is ready and the assigned rider is within the pickup threshold."
                evidence.append({"assigned_at": timestamps.get("rider_assigned_at"),
                                 "age_seconds": int(age),
                                 "threshold_seconds": settings.pickup_delay_threshold_seconds})
        elif not order.get("rider_id") and not active_offers and ready:
            age = max(0, (now - ready).total_seconds())
            if order.get("dispatch_attempts", 0) > 0 and age >= settings.no_rider_delay_threshold_seconds:
                stage("NO_RIDER_AVAILABLE", "Dispatch has attempted assignment and has no active rider offer.",
                      {"ready_at": timestamps.get("ready_at"), "dispatch_state": order.get("dispatch_state"),
                       "dispatch_attempts": order.get("dispatch_attempts"), "age_seconds": int(age),
                       "threshold_seconds": settings.no_rider_delay_threshold_seconds})
            else:
                reason = "ON_TRACK"
                explanation = "The ready order is in dispatch; available capacity has not been disproved."
                evidence.append({"dispatch_state": order.get("dispatch_state"),
                                 "dispatch_attempts": order.get("dispatch_attempts"),
                                 "active_offers": len(active_offers), "age_seconds": int(age)})
        else:
            reason = "UNKNOWN"
            explanation = "Dispatch history is insufficient to classify the rider assignment."
    elif status == "PICKED_UP":
        age = max(0, (now - picked_up).total_seconds()) if picked_up else None
        threshold = settings.delivery_delay_threshold_seconds
        if age is None:
            reason = "UNKNOWN"
            explanation = "The order history does not contain a pickup timestamp."
        elif age >= threshold:
            stage("DELIVERY_DELAY", "The order has been in delivery beyond the configured threshold.",
                  {"picked_up_at": timestamps.get("picked_up_at"), "age_seconds": int(age),
                   "threshold_seconds": threshold, "eta_seconds": eta.get("eta_seconds")})
        elif order.get("rider_id") and location.get("rider_id") and not location.get("fresh"):
            seen = _parse(location.get("last_seen_at"))
            if location.get("offline_event_at"):
                stage("RIDER_OFFLINE", "The dispatch worker recorded the assigned rider going offline.",
                      {"offline_event_at": location.get("offline_event_at")})
            elif seen and max(0, (now - seen).total_seconds()) >= settings.location_offline_seconds:
                stage("RIDER_OFFLINE", "The assigned rider's last recorded location is older than the online threshold.",
                      {"last_seen_at": location.get("last_seen_at"),
                       "age_seconds": int((now - seen).total_seconds()),
                       "threshold_seconds": settings.location_offline_seconds})
            else:
                reason = "UNKNOWN"
                explanation = "A fresh rider location is unavailable, but offline status is not established."
        else:
            reason = "ON_TRACK"
            explanation = "The picked-up order is within the configured delivery threshold."
            evidence.append({"picked_up_at": timestamps.get("picked_up_at"), "age_seconds": int(age),
                             "threshold_seconds": threshold, "eta_seconds": eta.get("eta_seconds")})

    return {"reason_code": reason, "explanation": explanation, "evidence": evidence,
            "relevant_timestamps": timestamps,
            "classified_at": now.isoformat(),
            "current_stage": status,
            "eta_seconds": eta.get("eta_seconds"),
            "eta_available": bool(eta.get("eta_available")),
            "rider_location_fresh": bool(location.get("fresh"))}
