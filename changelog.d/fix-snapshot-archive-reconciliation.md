### Fix: Recover interrupted snapshot archives

A private, empty archive reservation can be reused. Review recognizes a finished
move even if the journal update was interrupted. The gateway refuses to replace
an existing destination. Repeated backup contents are scanned once per review.
