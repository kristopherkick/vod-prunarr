def truncate_with_warning(v, max_length=None, label=""): return v[:max_length]

LOCKS = set()
def is_task_lock_held(name, pk): return (name, pk) in LOCKS
