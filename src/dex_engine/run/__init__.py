"""One pass over an instance: the work of a run that needs no judgment.

``run_pass`` takes the steps in order. ``listing`` reads off the instance
what is left, ``jobs`` is each thing in it that is a session's to do,
``writeup`` tells which steps of an item's write-up are done, and
``health`` says when the health check is due. ``handover`` holds what is
owed against the lists sessions were given, and ``unfinished`` files the
kinds of job none could finish.
``branch`` tells a checkout a run can work in from one it must not touch, and
``state`` finds the state files that will not read.
``git`` is the one place the engine writes to an instance's git, ``tree``
tells what changed in it, ``lock`` keeps two passes out of one instance, and
``memory`` holds what one run leaves for the next.
"""
