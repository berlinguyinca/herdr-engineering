### Fix: let the fleet controller poll an active Pi reload

A reload that is still running stays pending until a later pass reads the result. The controller no longer treats this as skipped maintenance requiring operator attention.
