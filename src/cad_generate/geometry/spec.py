"""A small parametric CSG language. No executable expressions come from a model."""

import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator


class GeometryRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, allow_inf_nan=False)


class Term(GeometryRecord):
    key: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}$")
    factor: FiniteFloat = Field(default=1, ge=-10000, le=10000)


class Scalar(GeometryRecord):
    """Linear expression in millimetres: offset + sum(parameter[key] * factor)."""

    terms: list[Term] = Field(default_factory=list, max_length=8)
    offset: FiniteFloat = Field(default=0, ge=-1000000, le=1000000)

    def evaluate(self, parameters: dict[str, float]) -> float:
        value = self.offset + sum(parameters[t.key] * t.factor for t in self.terms)
        if not math.isfinite(value) or abs(value) > 1000000:
            raise ValueError("Geometry expression exceeds finite coordinate limits")
        return value


Vector = Annotated[list[Scalar], Field(min_length=3, max_length=3)]


class Box(GeometryRecord):
    kind: Literal["box"] = "box"
    origin: Vector  # lower corner, in world XYZ
    size: Vector


class Cylinder(GeometryRecord):
    kind: Literal["cylinder"] = "cylinder"
    origin: Vector  # centre of bottom circular face; axis is +Z
    diameter: Scalar
    height: Scalar


class Feature(GeometryRecord):
    id: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}$")
    operation: Literal["add", "cut"]
    primitive: Box | Cylinder


class Design(GeometryRecord):
    schema_version: Literal[1] = 1
    features: list[Feature] = Field(min_length=1, max_length=32)
    notes: str = ""

    @model_validator(mode="after")
    def validate_features(self):
        if self.features[0].operation != "add":
            raise ValueError("The first feature must add material")
        ids = [f.id for f in self.features]
        if len(ids) != len(set(ids)):
            raise ValueError("Feature identifiers must be unique")
        for feature in self.features:
            primitive = feature.primitive
            dimensions = (
                primitive.size
                if isinstance(primitive, Box)
                else [primitive.diameter, primitive.height]
            )
            if any(not any(t.factor != 0 for t in scalar.terms) for scalar in dimensions):
                raise ValueError("Every primitive dimension must reference a named measurement")
        return self

    def scalars(self):
        for feature in self.features:
            primitive = feature.primitive
            yield from primitive.origin
            if isinstance(primitive, Box):
                yield from primitive.size
            else:
                yield primitive.diameter
                yield primitive.height

    def references(self) -> set[str]:
        return {term.key for scalar in self.scalars() for term in scalar.terms}

    def resolve(self, parameters: dict[str, float]) -> list[dict]:
        result = []
        for feature in self.features:
            primitive = feature.primitive
            origin = [s.evaluate(parameters) for s in primitive.origin]
            dimensions = (
                [s.evaluate(parameters) for s in primitive.size]
                if isinstance(primitive, Box)
                else [
                    primitive.diameter.evaluate(parameters),
                    primitive.height.evaluate(parameters),
                ]
            )
            if any(d < 0.001 or d > 100000 for d in dimensions):
                raise ValueError(f"Feature {feature.id} dimensions must be 0.001–100000 mm")
            result.append(
                {
                    "id": feature.id,
                    "operation": feature.operation,
                    "kind": primitive.kind,
                    "origin": origin,
                    "dimensions": dimensions,
                }
            )
        return result


def compile_script(design: Design, parameters: dict[str, float]) -> str:
    """Compile trusted templates with escaped keys and finite numeric operands only."""
    design.resolve(parameters)

    def expression(scalar):
        return " + ".join(
            [repr(float(scalar.offset))]
            + [f"parameters[{t.key!r}] * {float(t.factor)!r}" for t in scalar.terms]
        )

    lines = [
        '"""Generated parametric CadQuery model. Parameters and coordinates use millimetres."""',
        "import cadquery as cq",
        "",
        f"PARAMETERS = {parameters!r}",
        "",
        "def build(parameters):",
    ]
    for index, feature in enumerate(design.features):
        p = feature.primitive
        coords = ", ".join(expression(s) for s in p.origin)
        if isinstance(p, Box):
            sizes = ", ".join(expression(s) for s in p.size)
            body = f"cq.Workplane('XY').box({sizes}, centered=(False, False, False))"
        else:
            body = (
                f"cq.Workplane('XY').circle(({expression(p.diameter)}) / 2)"
                f".extrude({expression(p.height)})"
            )
        lines.append(f"    f{index} = {body}.translate(({coords}))")
        if index == 0:
            lines.append("    result = f0")
        else:
            operation = "union" if feature.operation == "add" else "cut"
            lines.append(f"    result = result.{operation}(f{index})")
    lines.extend(["    return result.clean()", "", "result = build(PARAMETERS)", ""])
    return "\n".join(lines)
