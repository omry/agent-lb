from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from app.core.balancer import ACCOUNT_ON_HOLD_REASON
from app.core.browser_profiles import profile_for
from app.core.config.settings import get_settings
from app.core.subscriptions import subscription_for
from app.core.utils.time import format_reset_time
from app.db.models import Account, AccountStatus, UsageHistory
from app.modules.accounts.schemas import AccountProblem
from app.modules.accounts.subscription_status import is_subscription_usable
from app.modules.federation.owner_health import OWNER_STALE_AFTER
from app.modules.federation.push_health import recent_push_rejection

OWNER_STALE_PROBLEM_CODES = frozenset({"owner_stale", "owner_push_rejected"})


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def account_problems(
    account: Account, primary: UsageHistory | None, secondary: UsageHistory | None
) -> list[AccountProblem]:
    now = datetime.now(UTC)
    problems: list[AccountProblem] = []
    settings = get_settings()
    if (
        account.owner_instance
        and account.owner_instance != settings.local_instance_id
        and account.access_expires_at
    ):
        expires_at = _utc(account.access_expires_at)
        if now - expires_at > OWNER_STALE_AFTER:
            rejection = recent_push_rejection(
                settings.federation_push_sources_path,
                owner_instance=account.owner_instance,
            )
            if rejection is not None:
                problems.append(
                    AccountProblem(
                        code="owner_push_rejected",
                        message=(
                            f"Owner {account.owner_instance} push updates rejected "
                            f"(HTTP {rejection.status_code}: {rejection.detail}; "
                            f"last rejected {rejection.rejected_at.isoformat()}); "
                            f"token expired {expires_at.isoformat()}."
                        ),
                    )
                )
            else:
                problems.append(
                    AccountProblem(
                        code="owner_stale",
                        message=(
                            f"Owner {account.owner_instance} has sent no push updates; "
                            f"token expired {expires_at.isoformat()}."
                        ),
                    )
                )
        elif expires_at - now <= timedelta(minutes=30):
            problems.append(
                AccountProblem(
                    code="owner_expiring",
                    message=f"Owner {account.owner_instance} push is overdue; mirrored token expires {expires_at.isoformat()}.",
                )
            )
    if account.status in {AccountStatus.QUOTA_EXCEEDED, AccountStatus.RATE_LIMITED}:
        reset = account.reset_at
        if reset is None:
            windows = [entry for entry in (secondary, primary) if entry is not None]
            exhausted = [entry for entry in windows if entry.used_percent is not None and entry.used_percent >= 100]
            governing = exhausted or windows
            reset = next((entry.reset_at for entry in governing if entry.reset_at is not None), None)
        if reset is not None and now.timestamp() - reset > 3600:
            problems.append(
                AccountProblem(
                    code="reset_missed",
                    message=f"Account remains {account.status.value} after reset {format_reset_time(reset)}.",
                )
            )
    observations = [_utc(entry.recorded_at) for entry in (primary, secondary) if entry and entry.recorded_at]
    if account.status in {AccountStatus.ACTIVE, AccountStatus.QUOTA_EXCEEDED} and observations:
        latest = max(observations)
        if now - latest > timedelta(hours=24):
            problems.append(
                AccountProblem(code="usage_stale", message=f"Last usage observation was {latest.isoformat()}.")
            )
    if account.status == AccountStatus.REAUTH_REQUIRED:
        profile = profile_for(account.email)
        command = (
            f"agent-lb reauth {account.email} (profile {profile.dir})"
            if profile
            else f"agent-lb profiles add {account.email} --dir <chrome dir>, then agent-lb reauth {account.email}"
        )
        problems.append(
            AccountProblem(
                code="reauth_required",
                message=f"Reauthentication required: {account.deactivation_reason or 'no reason recorded'}. Run: {command}.",
            )
        )
    if account.status not in {AccountStatus.PAUSED, AccountStatus.DEACTIVATED} and not is_subscription_usable(account):
        problems.append(
            AccountProblem(
                code="subscription_refused",
                message=f"Provider refuses this subscription, so routing skips the account and its usage is no longer observed: {account.subscription_notes or account.deactivation_reason or 'no detail recorded'} Relogin won't help; resubscribe at the provider's billing page, then the account pulse or POST /api/accounts/{account.id}/subscription/check restores it.",
            )
        )
    if account.status == AccountStatus.DEACTIVATED and account.deactivation_reason == ACCOUNT_ON_HOLD_REASON:
        problems.append(
            AccountProblem(
                code="account_on_hold",
                message="Anthropic has put this account on hold (billing/account issue); relogin won't help. Resolve it on claude.ai billing/support; agent-lb reactivates it automatically once a refresh succeeds.",
            )
        )
    subscription = subscription_for(account.email)
    if subscription:
        days = (date.fromisoformat(subscription.renews_on) - now.date()).days
        if subscription.payment != "card" and days <= 7:
            problems.append(
                AccountProblem(
                    code="renewal_payment",
                    message=f"Subscription {subscription.plan} renews {subscription.renews_on} on a {subscription.payment} payment method. The recard watcher asks for a Link card a few days before the renewal date; to do it by hand run: agent-lb recard start {account.email}. For a permanent card, run: agent-lb subscriptions set {account.email} --payment card.",
                )
            )
        elif subscription.payment == "card" and days < -2:
            problems.append(
                AccountProblem(
                    code="renewal_stale",
                    message=f"Renewal date {subscription.renews_on} passed; confirm the renewal and update: agent-lb subscriptions set {account.email} --renews-on <next date>.",
                )
            )
    return problems
