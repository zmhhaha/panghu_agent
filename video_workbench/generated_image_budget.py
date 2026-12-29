"""Bound image counts and per-image repairs using the durable resource ledger."""
from agent_service.profiles.video_resource_plan_contract import IMAGE
from .resource_plan import require
from .resource_producer_catalog import image_limit


def image_budget(request):
    if 'image_budget' not in request:
        return dict(max_images=image_limit(), max_repairs=1)
    value = request['image_budget']
    require(type(value) is dict and set(value) in ({'max_jobs', 'max_repairs'}, {'max_images', 'max_repairs'})
            and type(value['max_repairs']) is int and 0 <= value['max_repairs'] <= 1,
            'generated_image_budget_invalid')
    key = 'max_jobs' if 'max_jobs' in value else 'max_images'
    require(type(value[key]) is int and 1 <= value[key] <= (32 if key == 'max_jobs' else 16),
            'generated_image_budget_invalid')
    return dict(value)


def graph_budget(budget, images, others):
    """Supply a default only for a graph without an explicit attempt budget."""
    if 'max_jobs' in budget:
        return dict(max_attempts=others + max(budget['max_jobs'], images, 2), max_attempts_per_node=2)
    require(images <= budget['max_images'], 'generated_image_budget_exceeded', 422)
    attempts = 1 + budget['max_repairs']
    result = dict(max_attempts=others + images * attempts, max_attempts_per_node=1 if others else attempts)
    if others and attempts > 1:
        result['max_image_attempts_per_node'] = attempts
    return result


def update_counts(run, view):
    counts = [len(node['attempts']) for node in view['nodes'].values() if node['definition']['producer'] == IMAGE]
    run.update(image_count=len(counts), image_jobs_used=sum(counts),
               image_repairs_used=sum(max(0, n - 1) for n in counts))


def can_generate(run, view, key):
    """Use the same limits for admission, automatic correction and manual retry."""
    budget, graph = run['image_budget'], view['budget']
    node = view['nodes'][key]
    attempts = len(node['attempts'])
    if (attempts > budget['max_repairs']
            or attempts >= graph.get('max_image_attempts_per_node', graph['max_attempts_per_node'])):
        return False
    remaining = graph['max_attempts'] - view['usage']['attempts']
    if 'max_jobs' in budget:
        return remaining > 0 and run['image_jobs_used'] < budget['max_jobs']
    # A pre-existing graph can have less headroom than the new default.
    # Keep one slot for every other image that still needs its first call.
    reserve = sum(1 for other, row in view['nodes'].items()
                  if other != key and row['definition']['producer'] == IMAGE
                  and not row['attempts'] and row['status'] != 'completed')
    return remaining > (reserve if attempts else 0)
