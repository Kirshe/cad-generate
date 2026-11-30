"""Planner boundary and an offline, deterministic implementation for development."""

from typing import ClassVar, Protocol

from .capabilities import CapabilityRegistry, UnsupportedCapability
from .models import Project, RequiredCheck, Task, WorkPlan


class Planner(Protocol):
    def plan(self, project: Project, capabilities: CapabilityRegistry) -> WorkPlan: ...


class ScriptedPlanner:
    """Route explicit intent, without inferring intent or reading drawing pixels.

    A live model adapter can implement Planner without owning execution or state.
    Until then only model_spec is advertised as a supported deliverable.
    """

    ROUTES: ClassVar[dict[str, str]] = {
        "part": "mechanical.prepare_spec",
        "drawing_2d": "drawings.prepare_spec",
        "building": "buildings.prepare_spec",
    }

    def plan(self, project: Project, capabilities: CapabilityRegistry) -> WorkPlan:
        if set(project.intent.outputs) != {"model_spec"}:
            raise UnsupportedCapability(
                "This foundation exports model_spec JSON only. CAD/mesh export backends are not connected yet."
            )
        capability = self.ROUTES.get(project.intent.representation)
        if capability is None:
            raise UnsupportedCapability(
                f"No installed modeling route for {project.intent.representation}"
            )
        measurements = [m.key for m in project.measurements.values() if m.required]

        def pinned_task(**kwargs):
            return Task(**kwargs, capability_version=capabilities.get(kwargs["capability"]).version)

        return WorkPlan(
            rationale=f"Scripted route selected {capability} from representation={project.intent.representation}; purpose={project.intent.purpose}. No image interpretation or geometry generation is performed.",
            tasks=[
                pinned_task(id="inventory", capability="documents.inventory"),
                pinned_task(
                    id="specification",
                    capability=capability,
                    dependencies=["inventory"],
                    measurements=measurements,
                    arguments={"representation": project.intent.representation},
                ),
                pinned_task(
                    id="validate",
                    capability="specification.validate",
                    dependencies=["specification"],
                    measurements=measurements,
                    arguments={"specification_task": "specification"},
                ),
            ],
            required_checks=[
                RequiredCheck(task_id="validate", name="measurements_resolved"),
                RequiredCheck(task_id="validate", name="specification_matches"),
            ],
        )
