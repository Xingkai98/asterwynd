"""Supervisor / Bot / Thread / Worker (Super-agent S2, issue #339/#353).

Lazy package boundary: callers import submodules explicitly (for example
``from agent.supervisor.service import SupervisorService``) so the Web server
does not pay import cost or side effects when ``supervisor.enabled`` is false.
"""
