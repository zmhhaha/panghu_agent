"""Fixed server-owned lifecycle budgets; no task-selected timeout policy."""
import math

DEFAULT_MAX_SECONDS = 3600
MODEL_REQUEST_BUDGET_CODES = ('model_step_budget_exhausted', 'model_budget_exhausted',
                              'model_job_budget_exhausted')
WIKISKILL_PROFILE = 'video.animation-wikiskill-compile.v4'
WIKISKILL_BUDGET_REVISION = '5'
WIKISKILL_PREPARATION_SECONDS = 3600
WIKISKILL_EXECUTION_SECONDS = 3600
MAX_LIFECYCLE_SECONDS = WIKISKILL_PREPARATION_SECONDS + WIKISKILL_EXECUTION_SECONDS


def compilation_data_revision(revision):
    """Budget revision five consumes the unchanged revision-four data contract."""
    return '4' if revision == WIKISKILL_BUDGET_REVISION else revision


def compilation_native_max_seconds(revision='1'):
    from .animation_wikiskill_contract import compilation_native_max_seconds as original
    return MAX_LIFECYCLE_SECONDS if revision == WIKISKILL_BUDGET_REVISION else original(revision)


def max_timeout_seconds(name, revision):
    return (MAX_LIFECYCLE_SECONDS if (name, revision) ==
            (WIKISKILL_PROFILE, WIKISKILL_BUDGET_REVISION) else DEFAULT_MAX_SECONDS)


def preparation_deadline(policy, deadline_at):
    if (policy.name, policy.revision) == (WIKISKILL_PROFILE, WIKISKILL_BUDGET_REVISION):
        return deadline_at - WIKISKILL_EXECUTION_SECONDS
    return None


def native_execution_seconds(policy):
    return (WIKISKILL_EXECUTION_SECONDS if preparation_deadline(policy, 0) is not None
            else policy.max_timeout_seconds)


def native_execution_window(policy, deadline_at, now):
    cutoff = preparation_deadline(policy, deadline_at)
    if cutoff is not None and now > cutoff:
        raise ValueError('worker_preparation_deadline_exceeded')
    seconds = native_execution_seconds(policy)
    return max(1, min(seconds, math.ceil(deadline_at - now))), min(deadline_at, now + seconds)


def valid_model_grant_expiry(policy, expires_at, now):
    return (type(expires_at) in (int, float) and math.isfinite(expires_at)
            and now < expires_at <= now + policy.max_timeout_seconds)
