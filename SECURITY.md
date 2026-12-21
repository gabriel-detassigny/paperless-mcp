# Security policy

This server holds a Paperless-ngx API token and lets an LLM act with it, so security reports are
very welcome.

## Reporting a vulnerability

Please report vulnerabilities **privately**, through GitHub:
[Security → Report a vulnerability](https://github.com/gabriel-detassigny/paperless-mcp/security/advisories/new).
Do not open a public issue for them.

Include what you can of: the affected version or commit, the transport (stdio or Streamable
HTTP), steps to reproduce, and the impact you expect. This is a personal open-source project
maintained on a best-effort basis: expect an acknowledgement within a week, and a fix or
mitigation plan once the report is confirmed. Reporters are credited in the advisory unless they
prefer otherwise.

## Supported versions

Only the latest release, and `main`, receive security fixes.

## Scope

In scope, for example:

- the Paperless API token or `MCP_AUTH_TOKEN` appearing in tool results, error messages or logs;
- `upload_document` reading a file outside `PAPERLESS_ALLOWED_UPLOAD_DIR`, or a file that is
  not a PDF or image;
- reaching the HTTP endpoint without a valid bearer token, or the server listening on a
  non-loopback address without one;
- a tool doing more than it documents, e.g. `update_document` changing a document's content,
  owner or permissions, or `delete_label` deleting a label that is still in use;
- vulnerabilities in the Docker image that come from how it is built.

Out of scope:

- vulnerabilities in Paperless-ngx itself (report them to
  [Paperless-ngx](https://github.com/paperless-ngx/paperless-ngx/security)) or in the MCP SDK;
- an LLM following instructions planted in a document (prompt injection) to call tools within
  their documented limits: the limits above are the defence, so a way around one of them is in
  scope;
- anything that requires the API token or shell access to the machine running the server.

See the [Security section of the README](README.md#security) for the protections in place.
