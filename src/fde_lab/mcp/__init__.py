"""Day 9: an MCP server that gives the assistant safe, scoped, read-only access to the simulated
legacy claims platform.

- `legacy.py`: the platform's SOAP service. **Simulated.**
- `soap.py`: the only code that talks to it: read actions only, escaped input, strict parsing,
  a cap on calls in flight, bounded retries.
- `tools.py`: the three tools, their argument checks, the access rule and the allow-lists of
  fields.
- `server.py`: the Model Context Protocol (JSON-RPC 2.0) methods.
- `transport.py`: the protocol over HTTP, with the Day 2 token check on every request.
- `naive.py`: the negative control, a pass-through wrapper over every legacy operation.
"""
