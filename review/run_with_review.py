"""Entry point that stands in for `python main.py`: read the switches, hook the review layer, then run the
original entry unchanged.

Its own status lines are printed rather than logged: at this point the project has not set up its logging
yet, and INFO records would be dropped. The per-role and per-stock lines come later, through `review.hook`."""

import os
import runpy
import sys

ENTRY = "main.py"


def prepare(root, env=None):
    """Make the project and this package importable, read the switches, install the hooks.
    Returns the lines to print before the original entry runs."""
    root = os.path.abspath(root)
    if root not in sys.path:
        sys.path.insert(0, root)
    from review import hook
    from review.config import load_config
    config = load_config(env)
    lines = ["[Review] {}".format(text) for text in config.warnings]
    if config.mode == "off":
        lines.append("[Review] disabled by REVIEW_MODE")
    elif hook.install(config):
        lines.append("[Review] hook installed (mode={} perspectives={} evidence_steps={} budget={}s)".format(
            config.mode, config.perspectives, config.evidence_steps, config.budget_seconds))
    else:
        lines.append("[Review] hook NOT installed: {}".format("; ".join(hook.LAST_MISSING)))
    return lines


def main():
    for line in prepare(os.getcwd()):
        print(line, flush=True)
    # A relative path on purpose: run_path sets sys.argv[0] and __file__ to what it is given, and with
    # `python main.py` both are the relative "main.py" as typed.
    runpy.run_path(ENTRY, run_name="__main__")


if __name__ == "__main__":
    main()
