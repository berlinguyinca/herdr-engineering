### Fix: inspector snapshots are written again on a large event log

- Why: every ten minutes the worker proved the snapshot complete by reading each inspector row, about 36 million on the
  live system. That outgrew the 120 s statement limit, so all 231 attempts in 48 hours failed and the stored snapshot was
  two days old.
- The count now comes from the sequence index, minus the few rows it must leave out. The same answer took 26 s on the live
  database. Starting the web server and a complete replay use the same count.
- A failed attempt names its error in the log instead of ending after the colon.
