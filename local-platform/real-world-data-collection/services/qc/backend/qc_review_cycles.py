"""Read-only accounting of the active review cycle; preserve revision history."""

def is_reopen(doc, previous):
    event=(doc.get('global_tags') or {}).get('trajectory_requalification') or {}
    return (doc.get('status')=='draft' and previous is not None
            and previous.get('status')=='rejected'
            and event.get('actor')=='admin/user-authorized-boundary-recheck'
            and event.get('previous_status')=='rejected'
            and event.get('previous_version')==previous.get('version')
            and type(doc.get('version')) is int
            and doc['version']==previous['version']+1
            and bool(event.get('policy_version')))


def active_review_index(history):
    latest, completed, transitions, reviewers, reopened = {}, {}, {}, {}, set()
    for doc in sorted(history,key=lambda d:(str(d.get('session_id','')),int(d.get('version',0)))):
        sid=doc.get('session_id')
        if not sid:continue
        previous=latest.get(sid)
        if is_reopen(doc,previous):
            completed.pop(sid,None)
            transitions.pop(sid,None)
            reviewers.pop(sid,None)
            reopened.add(sid)
        name=(str(doc.get('operator') or '').strip()
              or str((doc.get('acceptance') or {}).get('reviewed_by') or '').strip())
        if name:reviewers[sid]=name
        status=doc.get('status')
        if status in {'approved','rejected'} and sid not in completed:completed[sid]=doc
        if status=='rejected' and (previous or {}).get('status')!='rejected':transitions[sid]=doc
        latest[sid]=doc
    return latest,completed,transitions,reviewers,reopened
