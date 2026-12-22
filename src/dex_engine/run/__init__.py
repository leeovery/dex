"""One pass over an instance: the work of a run that needs no judgment.

``git`` is the one place the engine writes to an instance's git, ``lock``
keeps two passes out of one instance, and ``memory`` holds what one run
leaves for the next.
"""
