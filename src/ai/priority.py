"""Which stories are 'top critical'. Such stories must never be dropped or rejected; if they repeat an earlier
story they are kept and labelled as updates instead."""


def is_critical(story: dict) -> bool:
    """True for a flaw on the CISA KEV list, a CVSS >= 9.0, or a reviewer importance >= 8."""
    try:
        cvss = float(story.get("cvss") or 0)
    except (TypeError, ValueError):
        cvss = 0.0
    try:
        importance = int(story.get("importance") or 0)
    except (TypeError, ValueError):
        importance = 0
    return bool(story.get("kev")) or cvss >= 9.0 or importance >= 8


def is_update(story: dict) -> bool:
    """A follow-up to an earlier story, or a critical repeat that is kept and labelled as an update."""
    return bool(story.get("is_followup") or story.get("update_label"))
