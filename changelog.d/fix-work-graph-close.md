### Fixed: Work graph shutdown releases its event loop
Repeatedly starting and stopping a graph service releases the pool, selector, sockets and loop thread, including when shutdown races startup. The pane test that deliberately opens 1,100 descriptors temporarily uses available hard-limit headroom and restores the original soft limit.
