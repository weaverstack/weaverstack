"""Python work that runs in Fabric, called in place or sent from a client.

In a notebook, the work is a function call. From a client, the equivalent Python
is sent to Fabric through Livy. A :class:`FabricProgram` carries both forms:

.. code-block:: text

    call()   → the payload, computed in this process
    source   → Python that computes the same payload and emits it

Both forms must return the same value. This mechanism is for a
run's deployed Python primitives; build reads and installs use statements.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class FabricProgram:
    """A named unit of Fabric work, as a call and as source a client sends.

    ``name`` identifies the work in timing and reporting. Use
    ``read_build_state``, not ``run_livy_body``.
    """

    name: str
    call: Callable[[], Any]
    source: str
    timeout: float | None = None
    detail: str | None = None
    #: Whether a submission that may already have reached Fabric can be sent
    #: again. A load that records itself cannot.
    resubmit: bool = True


@dataclass(frozen=True)
class FabricRun:
    """A load or test run, as it runs here and as Fabric runs it whole.

    ``call`` runs it with the Session given. ``entry`` is a module-level
    function Fabric imports and calls with a Session, the Workspace and
    ``arguments()``; it returns the report as data, which ``decode`` turns into
    the report ``call`` returns.

    ``divide`` lets a client run the part that needs no Spark itself, while
    Spark starts, and send only the rest. It returns that part and the part
    Fabric runs, as runs of their own, or ``None`` when nothing divides off;
    ``combine`` makes the whole run's report from theirs. Only a run whose
    nodes are independent of one another divides.
    """

    name: str
    #: Whether the run executes anything on Spark.
    needs_spark: bool
    call: Callable[[Any], Any]
    entry: Callable[..., dict]
    arguments: Callable[[], dict]
    decode: Callable[[dict], Any]
    records_catalogue: bool = True
    divide: Callable[[], tuple["FabricRun", "FabricRun"] | None] | None = None
    combine: Callable[[Any, Any], Any] | None = None

    def __post_init__(self) -> None:
        if self.divide is not None and self.combine is None:
            raise ValueError(f"A {self.name} run that divides needs combine.")


__all__ = ["FabricProgram", "FabricRun"]
