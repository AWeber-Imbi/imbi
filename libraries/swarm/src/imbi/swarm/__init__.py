"""Swarm engine (ADR 0029).

The engine of the ``imbi-automations`` CLI, moved into Imbi. It applies
one ``workflow.toml`` definition to Imbi projects. The entry points are
in ``imbi.swarm.entrypoints``. This module and ``imbi.swarm.models``
import no engine dependency.
"""

from importlib import metadata

__version__ = metadata.version('imbi-swarm')
