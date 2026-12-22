"""One pass over an instance: the work of a run that needs no judgment.

``run_pass`` takes the steps in order, ``jobs`` reads off the instance what
is left for a session, and ``health`` says when the health check is due.
``git`` is the one place the engine writes to an instance's git, ``tree``
tells what changed in it, ``lock`` keeps two passes out of one instance, and
``memory`` holds what one run leaves for the next.
"""
