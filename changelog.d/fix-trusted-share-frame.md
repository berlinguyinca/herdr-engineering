### Fix: Keep author attribution and sign-in outside shared HTML

Shared pages now run in a sandboxed frame. Relative links stay inside it, while the outer page keeps the author label, sign-in and annotation controls beyond the reach of author scripts. Browsers need to send Fetch Metadata for framed content. Fixes #972.
