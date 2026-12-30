### Fix: refuse every network address form in session accounting

- The accounting ledger accepted an IPv4 address with a trailing dot and an IPv6 address written out in full, although
  the documentation says addresses are refused.
- Both are now refused. Version numbers and ordinary references are still accepted.
