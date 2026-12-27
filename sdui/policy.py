"""Location-scoped mobile delegation. The dashboard role and location mapping remain authoritative."""
from fastapi import HTTPException

ACTIONS = frozenset("""
access.manage team.create catalog.view catalog.edit catalog.initialize catalog.create catalog.delete catalog.prices catalog.reorder catalog.visibility catalog.availability catalog.import catalog.export catalog.restore
tables.view tables.add tables.delete tables.seat tables.move tables.release tables.guests tables.bill tables.paid
orders.tax_override orders.create orders.discount orders.packaging orders.cash orders.upi orders.split orders.clear
inventory.view inventory.close procurement.raise procurement.receive reports.view reports.export
shop.edit payments.edit taxes.edit device.printer device.appearance device.sync device.update
device.reset_orders device.reset_catalog device.reset_all
""".split())
DEFAULT_CART = frozenset("""
catalog.view tables.view tables.seat tables.move tables.release tables.guests tables.bill tables.paid
orders.create orders.cash orders.upi orders.split orders.clear orders.packaging
inventory.view inventory.close procurement.raise procurement.receive device.printer device.appearance
device.sync device.update
""".split())
CHAIN = {'admin78': 'owner', 'owner': 'franchise_owner', 'franchise_owner': 'cart_owner'}
LEADS = {*CHAIN, 'cart_owner'}
DEVICE = {x for x in ACTIONS if x.startswith('device.') and 'reset' not in x}


def ceiling(user):
    role = user['role']
    if role in LEADS:
        return ACTIONS
    if role in ('cart','nexora:manager','nexora:staff'):
        return ACTIONS - {'access.manage','team.create'}
    if role == 'inventory_manager':
        return DEVICE | {x for x in ACTIONS if x.startswith(('inventory.', 'procurement.'))}
    # Custom dashboard roles (including manager/staff) cannot exceed their module map.
    allowed = set(DEVICE)
    for action in ACTIONS:
        area, verb = action.split('.')
        module = {'orders':'sales', 'reports':'sales', 'tables':'sales', 'catalog':'menu'}.get(area,area)
        if module not in {'sales','inventory','procurement','menu'}:
            continue
        mode = 'r' if verb == 'view' else 'w'
        keys = ('menu','catalog') if module == 'menu' else (module,)
        if any((user.get('modules') or {}).get(k,{}).get(mode) is True for k in keys):
            allowed.add(action)
    return allowed


def direct(parent, child):
    if parent in CHAIN:
        return child == CHAIN[parent] or (parent == 'admin78' and child == 'inventory_manager')
    return parent == 'cart_owner' and child not in LEADS | {'inventory_manager'}


def effective(users, uid, seen=frozenset()):
    u = users.get(uid)
    if not u or uid in seen:
        return set()
    if u['role'] == 'admin78':
        return ACTIONS
    if not u.get('parent'):
        return DEFAULT_CART if u['role']=='cart' and not u.get('revision') else set()
    parent = users.get(u['parent'])
    if not parent or u['parent_role'] != parent['role'] or u['subject_role'] != u['role']:
        return set()
    if not direct(parent['role'], u['role']):
        return set()
    upper = effective(users, u['parent'], seen | {uid})
    if 'access.manage' not in upper:
        return set()
    return upper & ceiling(u) & set(u['actions'])


def grant(users, uid, target, actions, revision):
    available = effective(users, uid)
    child = users.get(target)
    if 'access.manage' not in available or not child or not direct(users[uid]['role'],child['role']):
        raise HTTPException(403, 'Only direct reports at this location can be managed')
    if child.get('parent') not in (None,uid) or not actions <= available & ceiling(child):
        raise HTTPException(403, 'Cannot delegate this access')
    if revision != (child.get('revision') or 0):
        raise HTTPException(409, 'Access changed. Refresh and try again.')


def require(actor, *actions):
    if actor['role']=='admin78' or not set(actions) <= actor['permissions']:
        raise HTTPException(403, 'Action not granted for this location')
