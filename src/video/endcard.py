"""Closing 'like, share and subscribe' scene appended to every video."""


def end_card(kind: str = "daily") -> dict:
    when = "every Monday" if kind == "weekly" else "every day"
    return {
        "kind": "endcard", "title": "Like, Share and Subscribe",
        "bullets": ["Like this video", "Share it with your team", "Subscribe for cyber news " + when],
        "narration": ("If this helped you, give it a like, share it with your team, and subscribe so you never miss "
                      f"a cybersecurity update {when}. Thanks for watching, and stay safe."),
        "story_idx": None, "severity": None, "source": None,
    }
