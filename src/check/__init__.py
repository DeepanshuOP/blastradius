"""``blastradius check``: did this change break something that worked before? (D-72)

Runs a pytest project's tests on the old code and on the new code, in temporary copies, and compares them test by
test. Standard library only: no model, no network, none of the graph, ml or rag extras.
"""
