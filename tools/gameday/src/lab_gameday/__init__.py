"""The lab's experiments: each a file that says what to break and what should happen.

A file's way: files.py reads it, model.py says which fields there are, rules.py
whether it can prove anything. translate.py makes a run of it, a list of steps in
JSON. engine.py has Chaos Toolkit call them one by one (steps.py). They reach the
lab only through seams.py, and checks.py judges what was read. verdict.py makes one
word of the journal.

run.py does a whole game day. real.py puts the running lab together, one module
for each promise in seams.py. fakes.py is a lab that isn't there, for tests.
"""
