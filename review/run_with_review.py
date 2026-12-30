"""Entry point that stands in for `python main.py`: read the switches, hook the review layer, then run the
original entry unchanged.

Its own status lines are printed rather than logged: at this point the project has not set up its logging
yet, and INFO records would be dropped. The per-role and per-stock lines come later, through `review.hook`.

One thing here is not the review layer's: before the project is imported, `review.netguard` gives the data
requests it makes without a timeout one, so that a request whose server stops answering cannot cost the run
a stock (run 44). It goes with the switches: `REVIEW_MODE=off` leaves it out too."""

import os
import runpy
import sys

ENTRY = "main.py"
CAP_VARIABLE = "ANTHROPIC_MAX_TOKENS"   # the project's ceiling for an explicit max_tokens on Anthropic routes


def _lift_output_cap(environ, needed):
    """Make the roles' output limit reachable, before anything of the project is imported.

    The project clamps an explicit max_tokens to ANTHROPIC_MAX_TOKENS (default 8,192), so in run 37 the roles
    asked for 16,384 tokens and got 8,192, and the devil's advocate spent all of it on reasoning. The variable
    is unset here: raise it to what the roles ask for. Were it set, that would be somebody's decision: leave it,
    and say so when it is lower. Nothing else is affected: the primary analysis takes its limit from the model
    entries, the market review asks for 8,192 and the evidence gatherer asks for nothing. Returns the line to
    print (None when there is nothing to say) and whether the variable was set here."""
    set = str(environ.get(CAP_VARIABLE) or "").strip()
    if set:
        try:
            lower = int(set) < needed
        except ValueError:
            lower = True
        return ("[Review] {}={} is below the roles' output limit {}; replies may be cut off".format(
            CAP_VARIABLE, set, needed) if lower else None), False
    environ[CAP_VARIABLE] = str(needed)
    return ("[Review] {} set to {}: the project clamps an explicit max_tokens to it (default 8192)".format(
        CAP_VARIABLE, needed), True)


def prepare(root, env=None):
    """Make the project and this package importable, read the switches, install the hooks.
    Returns the lines to print before the original entry runs."""
    root = os.path.abspath(root)
    if root not in sys.path:
        sys.path.insert(0, root)
    from review import hook, netguard, roles
    from review.config import load_config
    config = load_config(env)
    lines = ["[Review] {}".format(text) for text in config.warnings]
    if config.mode == "off":
        lines.append("[Review] disabled by REVIEW_MODE")
        return lines
    lines.append(netguard.install())   # before the project is imported: no data request may start without it
    cap_line, set_here = _lift_output_cap(os.environ, roles.MAX_TOKENS)   # before the project is imported
    if hook.install(config):
        if cap_line:
            lines.append(cap_line)
        lines.append("[Review] hook installed (mode={} perspectives={} evidence_steps={} budget={}s "
                     "devil_on_watch={} backfill_history={} hk_data={} hk_history={})".format(
                         config.mode, config.perspectives, config.evidence_steps, config.budget_seconds,
                         str(config.devil_on_watch).lower(), str(config.backfill_history).lower(), config.hk_data,
                         str(config.hk_history).lower()))
    else:
        if set_here:
            del os.environ[CAP_VARIABLE]   # nothing is going to ask for the limit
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
