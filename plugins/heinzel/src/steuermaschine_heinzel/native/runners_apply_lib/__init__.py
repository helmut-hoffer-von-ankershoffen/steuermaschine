"""`sm self runners apply`: the reviewed runner scripts of the management repository's origin/main, rolled to each VM
host one at a time, after a drain (source.py: the exact bytes; host.py: the read-only probe and the write steps;
rollout.py: the plan, the guards and the order)."""
