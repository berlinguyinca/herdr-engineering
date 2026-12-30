### Fix: release abandoned collaboration log writers

An unreachable writer now releases its file descriptor and advisory lock, including when it belongs to a reference cycle. Closing a writer waits for any active append. Later writes fail before they can touch another file that reused the descriptor (#590, #651).
