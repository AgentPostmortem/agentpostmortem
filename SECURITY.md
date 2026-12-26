# Security policy

Please report security issues privately to work@royalpinto007.com with "AgentPostmortem security" in the subject. Do not open a public issue.

We aim to acknowledge reports within three working days and to agree a disclosure date with you.

Managed recovery tests execute trusted agent code in child processes with the caller’s permissions. Use synthetic inputs and inspect artifacts before sharing. The worker boundary provides restart isolation, not a sandbox. It does not need credentials for the benchmark itself. Model mode reads provider keys from environment variables only; never put keys in scenario files or results.
